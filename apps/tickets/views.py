from django.contrib import messages
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import ListView, DetailView, CreateView, UpdateView, View, TemplateView
from datetime import timedelta
from urllib.parse import urlencode
import json
import logging

from apps.tickets.utils import business_hours_between

from apps.core.mixins import TechnicianRequiredMixin, SupervisorRequiredMixin
from apps.accounts.models import CustomUser, RequesterProfile
from .models import Ticket, TimeEntry, TicketObservation, StatusHistory, SLAConfig, Location, Device, BrowserPushSubscription
from .forms import (
    TicketSubmitForm, TicketEditForm,
    TimeEntryForm, ObservationForm,
    TicketAssignForm, TicketStatusForm,
    LocationForm, DeviceForm,
)
from .services import create_ticket_from_submission
from .whatsapp import send_whatsapp_text_message, send_ticket_feedback_template
from .whatsapp_bot import extract_whatsapp_messages, process_incoming_whatsapp_message


logger = logging.getLogger(__name__)


class RequesterLookupView(View):
    """Endpoint público — retorna nome do solicitante pela matrícula."""
    def get(self, request):
        matricula = request.GET.get('matricula', '').strip()
        if not matricula:
            return JsonResponse({'found': False})
        try:
            requester = RequesterProfile.objects.get(matricula=matricula)
            return JsonResponse({
                'found': True,
                'full_name': requester.full_name,
                'whatsapp_phone': requester.whatsapp_phone,
            })
        except RequesterProfile.DoesNotExist:
            return JsonResponse({'found': False})


class LastTicketByMatriculaApiView(View):
    http_method_names = ['get']

    def get(self, request, *args, **kwargs):
        matricula = request.GET.get('matricula', '').strip()
        if not matricula:
            return JsonResponse({'found': False, 'error': 'missing_matricula'}, status=400)

        ticket = (
            Ticket.objects.select_related('requester', 'location', 'device')
            .filter(requester__matricula=matricula)
            .order_by('-created_at')
            .first()
        )
        if ticket is None:
            return JsonResponse({'found': False})

        return JsonResponse(
            {
                'found': True,
                'ticket': {
                    'id': ticket.id,
                    'ticket_number': ticket.ticket_number,
                    'title': ticket.title,
                    'description': ticket.description,
                    'status': ticket.status,
                    'priority': ticket.priority,
                    'category': ticket.category,
                    'created_at': ticket.created_at.isoformat(),
                },
                'location': (
                    {
                        'id': ticket.location_id,
                        'name': ticket.location.name,
                        'description': ticket.location.description,
                    }
                    if ticket.location
                    else None
                ),
            }
        )


class TicketHistoryByMatriculaApiView(View):
    http_method_names = ['get']

    def get(self, request, *args, **kwargs):
        matricula = request.GET.get('matricula', '').strip()
        if not matricula:
            return JsonResponse(
                {'found': False, 'error': 'missing_matricula', 'tickets': []},
                status=400,
            )

        status_filter = request.GET.get('status', '').strip()
        allowed_statuses = {Ticket.OPEN, Ticket.RESOLVED}
        if status_filter and status_filter not in allowed_statuses:
            return JsonResponse(
                {'found': False, 'error': 'invalid_status', 'tickets': []},
                status=400,
            )

        tickets = Ticket.objects.filter(requester__matricula=matricula, is_hidden=False)
        if status_filter:
            tickets = tickets.filter(status=status_filter)
        tickets = tickets.select_related('requester').order_by('-created_at')

        results = [
            {
                'id': ticket.id,
                'ticket_number': ticket.ticket_number,
                'title': ticket.title,
                'description': ticket.description,
                'status': ticket.status,
                'status_display': ticket.get_status_display(),
                'status_class': ticket.status_class(),
                'created_at': ticket.created_at.isoformat(),
                'created_at_display': timezone.localtime(ticket.created_at).strftime('%d/%m/%Y %H:%M'),
                'detail_url': reverse('tickets:detail', kwargs={'pk': ticket.pk}),
            }
            for ticket in tickets
        ]
        return JsonResponse({'found': bool(results), 'tickets': results})


class DeviceListApiView(View):
    http_method_names = ['get']

    def get(self, request, *args, **kwargs):
        devices = list(
            Device.objects.filter(is_active=True)
            .order_by('name')
            .values('id', 'name', 'description')
        )
        return JsonResponse({'devices': devices})


@method_decorator(csrf_exempt, name='dispatch')
class PushSubscriptionView(TechnicianRequiredMixin, View):
    http_method_names = ['post', 'delete']

    def post(self, request, *args, **kwargs):
        try:
            payload = json.loads(request.body or b'{}')
        except json.JSONDecodeError:
            return JsonResponse({'error': 'invalid_json'}, status=400)

        endpoint = str(payload.get('endpoint', '')).strip()
        keys = payload.get('keys') or {}
        p256dh = str(keys.get('p256dh', '')).strip()
        auth = str(keys.get('auth', '')).strip()

        if not endpoint or not p256dh or not auth:
            return JsonResponse({'error': 'invalid_subscription'}, status=400)

        subscription, _ = BrowserPushSubscription.objects.update_or_create(
            endpoint=endpoint,
            defaults={
                'user': request.user,
                'p256dh': p256dh,
                'auth': auth,
                'user_agent': request.META.get('HTTP_USER_AGENT', '')[:255],
                'is_active': True,
            },
        )
        return JsonResponse({'status': 'subscribed', 'id': subscription.id})

    def delete(self, request, *args, **kwargs):
        try:
            payload = json.loads(request.body or b'{}')
        except json.JSONDecodeError:
            return JsonResponse({'error': 'invalid_json'}, status=400)

        endpoint = str(payload.get('endpoint', '')).strip()
        if not endpoint:
            return JsonResponse({'error': 'invalid_subscription'}, status=400)

        BrowserPushSubscription.objects.filter(endpoint=endpoint, user=request.user).update(is_active=False)
        return JsonResponse({'status': 'unsubscribed'})


class TicketListView(TechnicianRequiredMixin, ListView):
    model = Ticket
    template_name = 'tickets/ticket_list.html'
    context_object_name = 'tickets'
    paginate_by = 20

    def _base_queryset(self):
        qs = Ticket.objects.select_related('requester', 'assigned_to', 'location', 'device').prefetch_related('time_entries').filter(is_hidden=False)
        user = self.request.user
        if user.role == 'TECHNICIAN':
            qs = qs.filter(Q(assigned_to=user) | Q(assigned_to__isnull=True))
        return qs

    def get_queryset(self):
        qs = self._base_queryset()
        user = self.request.user

        status = self.request.GET.get('status')
        priority = self.request.GET.get('priority')
        assigned = self.request.GET.get('assigned')
        area = self.request.GET.get('area')
        search = self.request.GET.get('q')

        if not status and not assigned:
            status = Ticket.OPEN

        if status:
            qs = qs.filter(status=status)
        if priority:
            qs = qs.filter(priority=priority)
        if assigned == 'me':
            qs = qs.filter(assigned_to=user)
        elif assigned == 'unassigned':
            qs = qs.filter(assigned_to__isnull=True)
        if area == 'none':
            qs = qs.filter(area='')
        elif area:
            qs = qs.filter(area=area)
        if search:
            qs = qs.filter(
                Q(title__icontains=search)
                | Q(description__icontains=search)
                | Q(ticket_number__icontains=search)
                | Q(requester__full_name__icontains=search)
                | Q(requester__matricula__icontains=search)
                | Q(assigned_to__full_name__icontains=search)
            )

        opened_from = parse_date(self.request.GET.get('opened_from', ''))
        opened_to = parse_date(self.request.GET.get('opened_to', ''))
        completed_from = parse_date(self.request.GET.get('completed_from', ''))
        completed_to = parse_date(self.request.GET.get('completed_to', ''))

        if opened_from:
            qs = qs.filter(created_at__date__gte=opened_from)
        if opened_to:
            qs = qs.filter(created_at__date__lte=opened_to)
        if completed_from or completed_to:
            qs = qs.annotate(completed_at=Coalesce('closed_at', 'resolved_at'))
            if completed_from:
                qs = qs.filter(completed_at__date__gte=completed_from)
            if completed_to:
                qs = qs.filter(completed_at__date__lte=completed_to)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        base_qs = self._base_queryset()
        active_statuses = [Ticket.OPEN, Ticket.IN_PROGRESS, Ticket.WAITING]
        current_filters = self.request.GET.copy()

        def build_query(**updates):
            params = {}
            if current_filters.get('q'):
                params['q'] = current_filters.get('q')
            for key, value in updates.items():
                if value not in (None, ''):
                    params[key] = value
            encoded = urlencode([(key, value) for key, value in params.items()])
            return f'?{encoded}' if encoded else reverse('tickets:list')

        def ticket_initials(ticket):
            name = (ticket.requester.full_name if ticket.requester else 'Sem solicitante').strip()
            pieces = [piece for piece in name.split() if piece]
            if not pieces:
                return 'SG'
            return ''.join(piece[0].upper() for piece in pieces[:2])

        def queue_label(ticket):
            segments = [ticket.get_area_display() or 'Triagem', ticket.get_category_display()]
            if ticket.device:
                segments.append(ticket.device.name)
            return ' / '.join(part for part in segments if part)

        for ticket in ctx['tickets']:
            ticket.requester_initials = ticket_initials(ticket)
            ticket.queue_label = queue_label(ticket)
            ticket.meta_label = ticket.device.name if ticket.device else (ticket.location.name if ticket.location else 'Sem contexto')
            ticket.progress_value = 100 if ticket.status in [Ticket.RESOLVED, Ticket.CLOSED] else 72 if ticket.status == Ticket.IN_PROGRESS else 46 if ticket.status == Ticket.WAITING else 24
            ticket.progress_class = 'bg-green-500' if ticket.status in [Ticket.RESOLVED, Ticket.CLOSED] else 'bg-amber-400' if ticket.status == Ticket.WAITING else 'bg-blue-500'

        ctx['status_tabs'] = [
            {
                'label': 'Abertos',
                'count': base_qs.filter(status=Ticket.OPEN).count(),
                'url': build_query(status=Ticket.OPEN, assigned=None),
                'active': current_filters.get('status') == Ticket.OPEN or (not current_filters.get('status') and not current_filters.get('assigned')),
            },
            {
                'label': 'Atribuidos a mim',
                'count': base_qs.filter(assigned_to=user, status__in=active_statuses).count(),
                'url': build_query(assigned='me', status=None),
                'active': current_filters.get('assigned') == 'me',
            },
            {
                'label': 'Em andamento',
                'count': base_qs.filter(status=Ticket.IN_PROGRESS).count(),
                'url': build_query(status=Ticket.IN_PROGRESS, assigned=None),
                'active': current_filters.get('status') == Ticket.IN_PROGRESS,
            },
            {
                'label': 'Aguardando',
                'count': base_qs.filter(status=Ticket.WAITING).count(),
                'url': build_query(status=Ticket.WAITING, assigned=None),
                'active': current_filters.get('status') == Ticket.WAITING,
            },
            {
                'label': 'Nao atribuidos',
                'count': base_qs.filter(assigned_to__isnull=True, status__in=active_statuses).count(),
                'url': build_query(assigned='unassigned', status=None),
                'active': current_filters.get('assigned') == 'unassigned',
            },
            {
                'label': 'Concluidos',
                'count': base_qs.filter(status__in=[Ticket.RESOLVED, Ticket.CLOSED]).count(),
                'url': build_query(status=Ticket.RESOLVED, assigned=None),
                'active': current_filters.get('status') in [Ticket.RESOLVED, Ticket.CLOSED],
            },
        ]

        quick_actions = list(
            base_qs.filter(status__in=active_statuses)
            .order_by('-priority', 'due_date', '-created_at')[:6]
        )
        due_soon = list(
            base_qs.filter(status__in=active_statuses, due_date__isnull=False)
            .order_by('due_date', 'created_at')[:6]
        )

        for ticket in quick_actions:
            ticket.requester_initials = ticket_initials(ticket)
            ticket.action_label = 'Assumir' if not ticket.assigned_to_id else 'Tratar'
        for ticket in due_soon:
            ticket.requester_initials = ticket_initials(ticket)
        ctx['quick_actions'] = quick_actions
        ctx['due_soon'] = due_soon
        ctx['page_summary'] = {
            'page': ctx['page_obj'].number,
            'pages': ctx['paginator'].num_pages,
            'total': ctx['paginator'].count,
        }
        ctx['status_choices'] = Ticket.STATUS_CHOICES
        ctx['priority_choices'] = Ticket.PRIORITY_CHOICES
        ctx['area_choices'] = Ticket.AREA_CHOICES
        ctx['technicians'] = CustomUser.objects.filter(is_active=True)
        ctx['filters'] = self.request.GET
        return ctx


class TicketReportsView(TechnicianRequiredMixin, View):
    template_name = 'tickets/ticket_reports.html'
    DEFAULT_WINDOW_DAYS = 30

    def get(self, request):
        today = timezone.localdate()
        default_start = today - timedelta(days=self.DEFAULT_WINDOW_DAYS - 1)

        date_from = parse_date(request.GET.get('date_from', '')) or default_start
        date_to = parse_date(request.GET.get('date_to', '')) or today
        if date_from > date_to:
            date_from, date_to = date_to, date_from

        qs = Ticket.objects.select_related('location', 'requester', 'assigned_to').prefetch_related('time_entries').filter(
            created_at__date__gte=date_from,
            created_at__date__lte=date_to,
            is_hidden=False,
        )

        area = request.GET.get('area', '').strip()
        location_id = request.GET.get('location', '').strip()
        priority = request.GET.get('priority', '').strip()
        status = request.GET.get('status', '').strip()

        if area:
            qs = qs.filter(area=area)
        if location_id:
            qs = qs.filter(location_id=location_id)
        if priority:
            qs = qs.filter(priority=priority)
        if status:
            qs = qs.filter(status=status)

        tickets = list(qs.order_by('created_at'))
        completed_statuses = {Ticket.RESOLVED, Ticket.CLOSED}

        def completion_at(ticket):
            return ticket.closed_at or ticket.resolved_at

        # Metricas de conclusao (finalizadas, SLA, tempo medio) usam a data de
        # CONCLUSAO dentro do periodo filtrado, nao a data de abertura: assim um
        # chamado aberto antes do periodo mas fechado dentro dele conta aqui, e um
        # chamado aberto no periodo mas ainda em aberto nao infla a taxa de SLA.
        completed_qs = Ticket.objects.select_related(
            'location', 'requester', 'assigned_to'
        ).prefetch_related('time_entries').filter(
            is_hidden=False,
            status__in=completed_statuses,
        ).filter(
            Q(resolved_at__date__gte=date_from, resolved_at__date__lte=date_to)
            | Q(closed_at__date__gte=date_from, closed_at__date__lte=date_to)
        )
        if area:
            completed_qs = completed_qs.filter(area=area)
        if location_id:
            completed_qs = completed_qs.filter(location_id=location_id)
        if priority:
            completed_qs = completed_qs.filter(priority=priority)
        if status:
            completed_qs = completed_qs.filter(status=status)

        open_count = sum(1 for ticket in tickets if ticket.status == Ticket.OPEN)
        completed_tickets = list(completed_qs)
        completed_count = len(completed_tickets)
        waiting_count = sum(1 for ticket in tickets if ticket.status == Ticket.WAITING)
        in_progress_count = sum(1 for ticket in tickets if ticket.status == Ticket.IN_PROGRESS)
        overdue_active_count = sum(1 for ticket in tickets if ticket.is_overdue)
        completed_late_count = sum(
            1
            for ticket in completed_tickets
            if ticket.due_date and completion_at(ticket) and completion_at(ticket).date() > ticket.due_date
        )
        completed_on_time_count = sum(
            1
            for ticket in completed_tickets
            if ticket.due_date and completion_at(ticket) and completion_at(ticket).date() <= ticket.due_date
        )
        sla_tracked_completed = completed_on_time_count + completed_late_count
        sla_compliance_rate = round((completed_on_time_count / sla_tracked_completed) * 100, 1) if sla_tracked_completed else 0
        tickets_per_day = round(len(tickets) / ((date_to - date_from).days + 1), 1)
        total_tickets = len(tickets)
        closure_rate = round((completed_count / total_tickets) * 100, 1) if total_tickets else 0

        def ticket_gross_hours(ticket):
            """Tempo bruto: horário comercial entre abertura e conclusão, ignorando apontamentos."""
            end = completion_at(ticket)
            return business_hours_between(ticket.created_at, end) if end else None

        def ticket_net_hours(ticket):
            """Tempo líquido: soma dos apontamentos (em horário comercial); sem apontamento, usa o bruto."""
            entries = ticket.time_entries.all()
            total_business_hours = 0.0
            has_entry = False
            for entry in entries:
                if not entry.started_at:
                    continue
                end = entry.ended_at
                if end is None and entry.duration_minutes is not None:
                    end = entry.started_at + timedelta(minutes=entry.duration_minutes)
                if end is None:
                    continue
                has_entry = True
                total_business_hours += business_hours_between(entry.started_at, end)
            if has_entry:
                return round(total_business_hours, 1)
            return ticket_gross_hours(ticket)

        gross_hours = [
            h for ticket in completed_tickets
            if (h := ticket_gross_hours(ticket)) is not None
        ]
        avg_gross_hours = round(sum(gross_hours) / len(gross_hours), 1) if gross_hours else 0

        net_hours = [
            h for ticket in completed_tickets
            if (h := ticket_net_hours(ticket)) is not None
        ]
        avg_net_hours = round(sum(net_hours) / len(net_hours), 1) if net_hours else 0

        daily_labels = []
        opened_by_day = {}
        completed_by_day = {}
        cursor = date_from
        while cursor <= date_to:
            label = cursor.strftime('%d/%m')
            iso_label = cursor.isoformat()
            daily_labels.append(label)
            opened_by_day[iso_label] = 0
            completed_by_day[iso_label] = 0
            cursor += timedelta(days=1)

        for ticket in tickets:
            key = ticket.created_at.date().isoformat()
            if key in opened_by_day:
                opened_by_day[key] += 1

        for ticket in completed_tickets:
            completed_at = completion_at(ticket)
            if completed_at:
                key = completed_at.date().isoformat()
                if key in completed_by_day:
                    completed_by_day[key] += 1

        daily_chart = {
            'labels': daily_labels,
            'opened': list(opened_by_day.values()),
            'completed': list(completed_by_day.values()),
        }

        status_order = [
            (Ticket.OPEN, 'Abertas'),
            (Ticket.IN_PROGRESS, 'Em andamento'),
            (Ticket.WAITING, 'Pendentes'),
            (Ticket.RESOLVED, 'Resolvidas'),
            (Ticket.CLOSED, 'Fechadas'),
        ]
        status_chart = {
            'labels': [label for _, label in status_order],
            'values': [sum(1 for ticket in tickets if ticket.status == value) for value, _ in status_order],
        }

        location_buckets = {}
        for ticket in tickets:
            label = ticket.location.name if ticket.location else 'Sem setor'
            location_buckets[label] = location_buckets.get(label, 0) + 1
        top_locations = sorted(location_buckets.items(), key=lambda item: item[1], reverse=True)[:8]
        location_chart = {
            'labels': [label for label, _ in top_locations],
            'values': [value for _, value in top_locations],
        }

        area_order = [
            (Ticket.DEVELOPMENT, 'Desenvolvimento'),
            (Ticket.INFRASTRUCTURE, 'Infraestrutura'),
            ('', 'Não definido'),
        ]
        area_chart = {
            'labels': [label for _, label in area_order],
            'totals': [sum(1 for ticket in tickets if ticket.area == value) for value, _ in area_order],
            'overdue': [sum(1 for ticket in tickets if ticket.area == value and ticket.is_overdue) for value, _ in area_order],
        }

        sla_priority_order = [
            Ticket.CRITICAL,
            Ticket.HIGH,
            Ticket.MEDIUM,
            Ticket.LOW,
        ]
        sla_priority_chart = {
            'labels': [],
            'on_time': [],
            'late': [],
        }
        for priority_value in sla_priority_order:
            label = dict(Ticket.PRIORITY_CHOICES).get(priority_value, priority_value)
            on_time = sum(
                1
                for ticket in completed_tickets
                if ticket.priority == priority_value
                and ticket.due_date
                and completion_at(ticket)
                and completion_at(ticket).date() <= ticket.due_date
            )
            late = sum(
                1
                for ticket in completed_tickets
                if ticket.priority == priority_value
                and ticket.due_date
                and completion_at(ticket)
                and completion_at(ticket).date() > ticket.due_date
            )
            sla_priority_chart['labels'].append(label)
            sla_priority_chart['on_time'].append(on_time)
            sla_priority_chart['late'].append(late)

        context = {
            'filters': {
                'date_from': date_from.isoformat(),
                'date_to': date_to.isoformat(),
                'area': area,
                'location': location_id,
                'priority': priority,
                'status': status,
            },
            'filter_choices': {
                'areas': Ticket.AREA_CHOICES,
                'locations': Location.objects.filter(is_active=True).order_by('name'),
                'priorities': Ticket.PRIORITY_CHOICES,
                'statuses': Ticket.STATUS_CHOICES,
            },
            'summary_cards': [
                {
                    'title': 'Ordens abertas',
                    'value': open_count,
                    'caption': f'{in_progress_count} em andamento no período filtrado',
                    'tone': 'blue',
                },
                {
                    'title': 'Ordens finalizadas',
                    'value': completed_count,
                    'caption': f'{completed_on_time_count} concluídas dentro do SLA',
                    'tone': 'emerald',
                },
                {
                    'title': 'Ordens pendentes',
                    'value': waiting_count,
                    'caption': f'{overdue_active_count} ativas vencidas aguardando ação',
                    'tone': 'amber',
                },
                {
                    'title': 'Finalizadas em atraso',
                    'value': completed_late_count,
                    'caption': 'Chamados encerrados após o prazo definido',
                    'tone': 'rose',
                },
                {
                    'title': 'Aberturas por dia',
                    'value': tickets_per_day,
                    'caption': f'Média diária entre {date_from.strftime("%d/%m")} e {date_to.strftime("%d/%m")}',
                    'tone': 'slate',
                },
                {
                    'title': 'Cumprimento de SLA',
                    'value': f'{sla_compliance_rate}%',
                    'caption': f'{sla_tracked_completed} chamados concluídos com SLA mensurável',
                    'tone': 'violet',
                },
                {
                    'title': 'Backlog vencido',
                    'value': overdue_active_count,
                    'caption': 'Chamados ativos já fora do prazo',
                    'tone': 'orange',
                },
                {
                    'title': 'Taxa de encerramento',
                    'value': f'{closure_rate}%',
                    'caption': f'{completed_count} encerrados de {total_tickets} abertos no período',
                    'tone': 'sky',
                },
                {
                    'title': 'Tempo médio de resolução (bruto)',
                    'value': f'{avg_gross_hours}h',
                    'caption': 'Horário comercial entre abertura e conclusão',
                    'tone': 'teal',
                },
                {
                    'title': 'Tempo médio de resolução (líquido)',
                    'value': f'{avg_net_hours}h',
                    'caption': 'Apontamentos em horário comercial; sem apontamento, usa o bruto',
                    'tone': 'cyan',
                },
            ],
            'daily_chart': daily_chart,
            'status_chart': status_chart,
            'location_chart': location_chart,
            'area_chart': area_chart,
            'sla_priority_chart': sla_priority_chart,
            'report_period_label': f'{date_from.strftime("%d/%m/%Y")} a {date_to.strftime("%d/%m/%Y")}',
        }
        return render(request, self.template_name, context)


class TicketPortalView(TemplateView):
    """Entrada publica para abrir ou consultar chamados."""
    template_name = 'tickets/ticket_portal.html'


class TicketSubmitView(CreateView):
    """Formulário público — não exige login."""
    template_name = 'tickets/ticket_submit.html'
    form_class = TicketSubmitForm

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        matricula = self.request.GET.get('matricula', '')
        if matricula:
            try:
                ctx['known_requester'] = RequesterProfile.objects.get(matricula=matricula)
            except RequesterProfile.DoesNotExist:
                pass

        # Mapa de SLAs para uso no JS do template
        slas = {s.priority: s.resolution_display for s in SLAConfig.objects.filter(is_active=True)}
        ctx['sla_map'] = slas
        ctx['sla_info'] = slas.get('MEDIUM', '')
        ctx['title_suggestions'] = [
            'Problema de rede',
            'Impressora',
            'cmgprod',
            'Innovaro',
            'Computador lento',
            'Trocar senha do Innovaro',
        ]
        return ctx

    def form_valid(self, form):
        whatsapp_phone = form.cleaned_data.get('whatsapp_phone', '').strip()
        ticket = create_ticket_from_submission(
            form,
            created_by=self.request.user if self.request.user.is_authenticated else None,
            requester_data={'whatsapp_phone': whatsapp_phone},
        )
        if ticket is None:
            return self.form_invalid(form)
        if not whatsapp_phone and ticket.requester and ticket.requester.whatsapp_phone:
            ticket.requester.whatsapp_phone = ''
            ticket.requester.save(update_fields=['whatsapp_phone'])
        messages.success(self.request, f'Chamado {ticket.ticket_number} aberto com sucesso!')
        return redirect('tickets:submit_new')


class TicketDetailView(TechnicianRequiredMixin, DetailView):
    model = Ticket
    template_name = 'tickets/ticket_detail.html'
    context_object_name = 'ticket'

    def get_queryset(self):
        return Ticket.objects.filter(is_hidden=False).select_related(
            'requester', 'assigned_to', 'created_by', 'asset', 'location', 'device'
        ).prefetch_related('observations__author', 'time_entries__technician', 'status_history__changed_by')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ticket = self.object
        user = self.request.user
        ctx['can_edit'] = ticket.can_edit(user)
        ctx['is_supervisor'] = user.is_supervisor
        ctx['technicians'] = CustomUser.objects.filter(is_active=True, role__in=['SUPERVISOR', 'TECHNICIAN'])
        ctx['devices'] = Device.objects.filter(is_active=True).order_by('name')
        ctx['time_entry_form'] = TimeEntryForm(initial={'technician': user})
        ctx['observation_form'] = ObservationForm()
        ctx['assign_form'] = TicketAssignForm(instance=ticket)
        ctx['status_form'] = TicketStatusForm(instance=ticket)
        return ctx


class TicketUpdateView(TechnicianRequiredMixin, UpdateView):
    model = Ticket
    form_class = TicketEditForm
    template_name = 'tickets/ticket_form.html'

    def dispatch(self, request, *args, **kwargs):
        ticket = get_object_or_404(Ticket, pk=kwargs['pk'])
        if not ticket.can_edit(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse('tickets:detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        messages.success(self.request, 'Chamado atualizado.')
        return super().form_valid(form)


class TicketAssignView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        form = TicketAssignForm(request.POST, instance=ticket)
        if form.is_valid():
            old_assigned = ticket.assigned_to
            updated = form.save(commit=False)
            updated.save(update_fields=['assigned_to'])
            StatusHistory.objects.create(
                ticket=ticket,
                changed_by=request.user,
                old_status=ticket.status,
                new_status=ticket.status,
                old_assigned_to=old_assigned,
                new_assigned_to=updated.assigned_to,
            )
            if is_ajax:
                return JsonResponse({
                    'ok': True,
                    'assigned_to_name': updated.assigned_to.full_name if updated.assigned_to else 'Não atribuído',
                })
            messages.success(request, 'Chamado delegado com sucesso.')
        elif is_ajax:
            return JsonResponse({'ok': False, 'error': 'invalid_form'}, status=400)
        return redirect('tickets:detail', pk=pk)


class TicketStatusView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied
        old_status = ticket.status
        form = TicketStatusForm(request.POST, instance=ticket)
        if form.is_valid():
            updated = form.save(commit=False)
            if updated.status in (Ticket.RESOLVED, Ticket.CLOSED) and not ticket.area:
                if is_ajax:
                    return JsonResponse(
                        {
                            'ok': False,
                            'error': 'area_required',
                            'status': old_status,
                            'status_display': ticket.get_status_display(),
                            'status_class': ticket.status_class(),
                        },
                        status=400,
                    )
                messages.error(request, 'Informe a area do chamado antes de finalizar.')
                return redirect('tickets:detail', pk=pk)
            if updated.status in (Ticket.RESOLVED, Ticket.CLOSED) and not ticket.time_entries.exists():
                if is_ajax:
                    return JsonResponse(
                        {
                            'ok': False,
                            'error': 'time_entry_required',
                            'status': old_status,
                            'status_display': ticket.get_status_display(),
                            'status_class': ticket.status_class(),
                        },
                        status=400,
                    )
                messages.error(request, 'Registre ao menos um periodo de tempo antes de finalizar.')
                return redirect('tickets:detail', pk=pk)
            if updated.status in (Ticket.RESOLVED, Ticket.CLOSED) and not ticket.requester_id:
                if is_ajax:
                    return JsonResponse(
                        {
                            'ok': False,
                            'error': 'requester_required',
                            'status': old_status,
                            'status_display': ticket.get_status_display(),
                            'status_class': ticket.status_class(),
                        },
                        status=400,
                    )
                messages.error(request, 'Informe o solicitante do chamado antes de finalizar.')
                return redirect('tickets:detail', pk=pk)
            if updated.status in (Ticket.RESOLVED, Ticket.CLOSED) and not ticket.device_id:
                if is_ajax:
                    return JsonResponse(
                        {
                            'ok': False,
                            'error': 'device_required',
                            'status': old_status,
                            'status_display': ticket.get_status_display(),
                            'status_class': ticket.status_class(),
                        },
                        status=400,
                    )
                messages.error(request, 'Informe o dispositivo do chamado antes de finalizar.')
                return redirect('tickets:detail', pk=pk)
            resolved_at_raw = request.POST.get('resolved_at', '').strip()
            if updated.status == Ticket.RESOLVED:
                if resolved_at_raw:
                    resolved_at = parse_datetime(resolved_at_raw)
                    if resolved_at is None:
                        if is_ajax:
                            return JsonResponse(
                                {
                                    'ok': False,
                                    'error': 'invalid_resolved_at',
                                    'status': old_status,
                                    'status_display': ticket.get_status_display(),
                                    'status_class': ticket.status_class(),
                                },
                                status=400,
                            )
                        messages.error(request, 'Data e hora informadas para resolucao sao invalidas.')
                        return redirect('tickets:detail', pk=pk)

                    if timezone.is_naive(resolved_at):
                        resolved_at = timezone.make_aware(resolved_at, timezone.get_current_timezone())
                    updated.resolved_at = resolved_at
                elif not ticket.resolved_at:
                    updated.resolved_at = timezone.now()
            if updated.status == Ticket.CLOSED and not ticket.closed_at:
                updated.closed_at = timezone.now()
            updated.save(update_fields=['status', 'resolved_at', 'closed_at'])
            StatusHistory.objects.create(
                ticket=ticket,
                changed_by=request.user,
                old_status=old_status,
                new_status=updated.status,
                old_assigned_to=ticket.assigned_to,
                new_assigned_to=ticket.assigned_to,
            )
            if old_status != Ticket.RESOLVED and updated.status == Ticket.RESOLVED:
                requester_phone = updated.requester.whatsapp_phone if updated.requester else ''
                if requester_phone:
                    try:
                        send_ticket_feedback_template(requester_phone, updated)
                    except Exception:
                        logger.exception('Falha ao enviar template de feedback via WhatsApp para o ticket %s', updated.ticket_number)
            if not is_ajax:
                messages.success(request, 'Status atualizado.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': True,
                        'status': ticket.status,
                        'status_display': ticket.get_status_display(),
                        'status_class': ticket.status_class(),
                        'sla_flag_label': ticket.sla_flag_label,
                        'sla_flag_class': ticket.sla_flag_class,
                        'resolved_at': ticket.resolved_at.isoformat() if ticket.resolved_at else None,
                        'closed_at': ticket.closed_at.isoformat() if ticket.closed_at else None,
                    }
                )
        elif is_ajax:
            return JsonResponse(
                {
                    'ok': False,
                    'error': 'invalid_status',
                    'status': old_status,
                    'status_display': ticket.get_status_display(),
                    'status_class': ticket.status_class(),
                },
                status=400,
            )
        next_url = request.POST.get('next', '').strip()
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect('tickets:detail', pk=pk)


class TicketAreaUpdateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied

        area = request.POST.get('area', '').strip()
        valid_areas = {value for value, _ in Ticket.AREA_CHOICES}
        if area and area not in valid_areas:
            if not is_ajax:
                messages.error(request, 'Area informada e invalida.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': False,
                        'error': 'invalid_area',
                        'area': ticket.area,
                        'area_display': ticket.get_area_display() or '-',
                    },
                    status=400,
                )
        else:
            ticket.area = area
            ticket.save(update_fields=['area', 'updated_at'])
            if not is_ajax:
                messages.success(request, 'Area atualizada.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': True,
                        'area': ticket.area,
                        'area_display': ticket.get_area_display() or '-',
                    }
                )

        next_url = request.POST.get('next', '').strip()
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect('tickets:list')


class TicketDeviceUpdateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied

        device_id = request.POST.get('device', '').strip()
        device = Device.objects.filter(pk=device_id, is_active=True).first() if device_id else None

        if device_id and device is None:
            if not is_ajax:
                messages.error(request, 'Dispositivo informado e invalido.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': False,
                        'error': 'invalid_device',
                        'device': ticket.device_id,
                        'device_display': ticket.device.name if ticket.device else '-',
                    },
                    status=400,
                )
        else:
            ticket.device = device
            ticket.save(update_fields=['device', 'updated_at'])
            if not is_ajax:
                messages.success(request, 'Dispositivo atualizado.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': True,
                        'device': ticket.device_id,
                        'device_display': ticket.device.name if ticket.device else '-',
                    }
                )

        next_url = request.POST.get('next', '').strip()
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect('tickets:list')


class TicketRequesterUpdateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied

        matricula = request.POST.get('matricula', '').strip()
        full_name = request.POST.get('full_name', '').strip()

        if not matricula or not full_name:
            if not is_ajax:
                messages.error(request, 'Informe a matricula e o nome do solicitante.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': False,
                        'error': 'invalid_requester',
                        'requester_name': ticket.requester.full_name if ticket.requester else '',
                        'requester_matricula': ticket.requester.matricula if ticket.requester else '',
                    },
                    status=400,
                )
        else:
            requester, created = RequesterProfile.objects.get_or_create(
                matricula=matricula,
                defaults={'full_name': full_name},
            )
            if not created and requester.full_name != full_name:
                requester.full_name = full_name
                requester.save(update_fields=['full_name'])

            ticket.requester = requester
            ticket.save(update_fields=['requester', 'updated_at'])
            if not is_ajax:
                messages.success(request, 'Solicitante vinculado ao chamado.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': True,
                        'requester_name': requester.full_name,
                        'requester_matricula': requester.matricula,
                    }
                )

        next_url = request.POST.get('next', '').strip()
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect('tickets:detail', pk=pk)


class TicketCategoryUpdateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied

        category = request.POST.get('category', '').strip()
        valid_categories = {value for value, _ in Ticket.CATEGORY_CHOICES}
        if category not in valid_categories:
            if not is_ajax:
                messages.error(request, 'Categoria informada e invalida.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': False,
                        'error': 'invalid_category',
                        'category': ticket.category,
                        'category_display': ticket.get_category_display(),
                    },
                    status=400,
                )
        else:
            ticket.category = category
            ticket.save(update_fields=['category', 'updated_at'])
            if not is_ajax:
                messages.success(request, 'Categoria atualizada.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': True,
                        'category': ticket.category,
                        'category_display': ticket.get_category_display(),
                    }
                )

        next_url = request.POST.get('next', '').strip()
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect('tickets:list')


class TicketPriorityUpdateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied

        priority = request.POST.get('priority', '').strip()
        valid_priorities = {value for value, _ in Ticket.PRIORITY_CHOICES}
        if priority not in valid_priorities:
            if not is_ajax:
                messages.error(request, 'Prioridade informada e invalida.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': False,
                        'error': 'invalid_priority',
                        'priority': ticket.priority,
                        'priority_display': ticket.get_priority_display(),
                        'priority_class': ticket.priority_class(),
                    },
                    status=400,
                )
        else:
            old_priority = ticket.priority
            old_priority_display = ticket.get_priority_display()
            ticket.priority = priority
            ticket.recalculate_due_date_from_sla()
            ticket.save(update_fields=['priority', 'due_date', 'updated_at'])
            StatusHistory.objects.create(
                ticket=ticket,
                changed_by=request.user,
                old_status=ticket.status,
                new_status=ticket.status,
                old_assigned_to=ticket.assigned_to,
                new_assigned_to=ticket.assigned_to,
                comment=(
                    f'Prioridade alterada de {old_priority_display} '
                    f'para {ticket.get_priority_display()}'
                ),
            )
            if not is_ajax:
                messages.success(request, 'Prioridade atualizada.')
            if is_ajax:
                return JsonResponse(
                    {
                        'ok': True,
                        'priority': ticket.priority,
                        'priority_display': ticket.get_priority_display(),
                        'priority_class': ticket.priority_class(),
                        'sla_flag_label': ticket.sla_flag_label,
                        'sla_flag_class': ticket.sla_flag_class,
                        'due_date': ticket.due_date.isoformat() if ticket.due_date else None,
                    }
                )

        next_url = request.POST.get('next', '').strip()
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect('tickets:list')


class TicketResolvedAtUpdateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied

        resolved_at_raw = request.POST.get('resolved_at', '').strip()
        if not resolved_at_raw:
            resolved_at = None
        else:
            resolved_at = parse_datetime(resolved_at_raw)
            if resolved_at is None:
                if not is_ajax:
                    messages.error(request, 'Data e hora informadas sao invalidas.')
                if is_ajax:
                    return JsonResponse(
                        {
                            'ok': False,
                            'error': 'invalid_resolved_at',
                            'resolved_at': ticket.resolved_at.isoformat() if ticket.resolved_at else None,
                            'resolved_at_display': timezone.localtime(ticket.resolved_at).strftime('%d/%m/%Y %H:%M') if ticket.resolved_at else 'Nao definido',
                        },
                        status=400,
                    )
                return redirect('tickets:detail', pk=pk)

            if timezone.is_naive(resolved_at):
                resolved_at = timezone.make_aware(resolved_at, timezone.get_current_timezone())

        old_resolved_at = ticket.resolved_at
        ticket.resolved_at = resolved_at
        ticket.save(update_fields=['resolved_at', 'updated_at'])

        if old_resolved_at != resolved_at:
            previous_label = timezone.localtime(old_resolved_at).strftime('%d/%m/%Y %H:%M') if old_resolved_at else 'Nao definido'
            current_label = timezone.localtime(resolved_at).strftime('%d/%m/%Y %H:%M') if resolved_at else 'Nao definido'
            StatusHistory.objects.create(
                ticket=ticket,
                changed_by=request.user,
                old_status=ticket.status,
                new_status=ticket.status,
                old_assigned_to=ticket.assigned_to,
                new_assigned_to=ticket.assigned_to,
                comment=f'Data/hora de resolucao alterada de {previous_label} para {current_label}',
            )

        if not is_ajax:
            messages.success(request, 'Data e hora de resolucao atualizadas.')
            return redirect('tickets:detail', pk=pk)

        return JsonResponse(
            {
                'ok': True,
                'resolved_at': ticket.resolved_at.isoformat() if ticket.resolved_at else None,
                'resolved_at_display': timezone.localtime(ticket.resolved_at).strftime('%d/%m/%Y %H:%M') if ticket.resolved_at else 'Nao definido',
                'resolved_at_input': timezone.localtime(ticket.resolved_at).strftime('%Y-%m-%dT%H:%M') if ticket.resolved_at else '',
            }
        )


class TicketDueDateUpdateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied

        due_date_raw = request.POST.get('due_date', '').strip()
        if not due_date_raw:
            due_date = None
        else:
            due_date = parse_date(due_date_raw)
            if due_date is None:
                if not is_ajax:
                    messages.error(request, 'Data informada para o novo prazo e invalida.')
                if is_ajax:
                    return JsonResponse(
                        {
                            'ok': False,
                            'error': 'invalid_due_date',
                            'due_date': ticket.due_date.isoformat() if ticket.due_date else None,
                            'due_date_display': ticket.due_date.strftime('%d/%m/%Y') if ticket.due_date else '-',
                        },
                        status=400,
                    )
                return redirect('tickets:detail', pk=pk)

        old_due_date = ticket.due_date
        ticket.due_date = due_date
        if due_date != old_due_date:
            ticket.is_rescheduled = True
        ticket.save(update_fields=['due_date', 'is_rescheduled', 'updated_at'])

        if old_due_date != due_date:
            previous_label = old_due_date.strftime('%d/%m/%Y') if old_due_date else 'Nao definido'
            current_label = due_date.strftime('%d/%m/%Y') if due_date else 'Nao definido'
            StatusHistory.objects.create(
                ticket=ticket,
                changed_by=request.user,
                old_status=ticket.status,
                new_status=ticket.status,
                old_assigned_to=ticket.assigned_to,
                new_assigned_to=ticket.assigned_to,
                comment=f'Ordem reprogramada: prazo alterado de {previous_label} para {current_label}',
            )

        if not is_ajax:
            messages.success(request, 'Ordem reprogramada com sucesso.')
            return redirect('tickets:detail', pk=pk)

        return JsonResponse(
            {
                'ok': True,
                'due_date': ticket.due_date.isoformat() if ticket.due_date else None,
                'due_date_display': ticket.due_date.strftime('%d/%m/%Y') if ticket.due_date else '-',
                'is_rescheduled': ticket.is_rescheduled,
                'sla_flag_label': ticket.sla_flag_label,
                'sla_flag_class': ticket.sla_flag_class,
            }
        )


class TimeEntryCreateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied
        form = TimeEntryForm(request.POST)
        if form.is_valid():
            entry = form.save(commit=False)
            entry.ticket = ticket
            entry.technician = request.user
            entry.save()
            if is_ajax:
                ticket.refresh_from_db()
                return JsonResponse({
                    'ok': True,
                    'entry': {
                        'technician': entry.technician.full_name if entry.technician else '—',
                        'started_at': timezone.localtime(entry.started_at).strftime('%d/%m/%Y %H:%M') if entry.started_at else '—',
                        'ended_at': timezone.localtime(entry.ended_at).strftime('%d/%m/%Y %H:%M') if entry.ended_at else '—',
                        'duration_minutes': str(entry.duration_minutes) if entry.duration_minutes is not None else '—',
                        'notes': entry.notes or '—',
                    },
                    'total_minutes': ticket.total_minutes,
                })
            messages.success(request, 'Registro de tempo adicionado.')
        else:
            if is_ajax:
                return JsonResponse({'ok': False, 'error': 'invalid_form'}, status=400)
            messages.error(request, 'Erro ao registrar tempo. Verifique os campos.')
        return redirect('tickets:detail', pk=pk)


class ObservationCreateView(TechnicianRequiredMixin, View):
    def post(self, request, pk):
        is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        ticket = get_object_or_404(Ticket, pk=pk)
        if not ticket.can_edit(request.user):
            raise PermissionDenied
        form = ObservationForm(request.POST)
        if form.is_valid():
            obs = form.save(commit=False)
            obs.ticket = ticket
            obs.author = request.user
            obs.save()
            if is_ajax:
                return JsonResponse({
                    'ok': True,
                    'observation': {
                        'body': obs.body,
                        'author': obs.author.full_name if obs.author else 'Sistema',
                        'created_at': timezone.localtime(obs.created_at).strftime('%d/%m/%Y %H:%M'),
                        'is_internal': obs.is_internal,
                    },
                })
            messages.success(request, 'Observação adicionada.')
        elif is_ajax:
            return JsonResponse({'ok': False, 'error': 'invalid_form'}, status=400)
        return redirect('tickets:detail', pk=pk)


class TicketHideView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        ticket = get_object_or_404(Ticket, pk=pk)
        ticket.is_hidden = True
        ticket.save(update_fields=['is_hidden', 'updated_at'])
        messages.success(request, f'Chamado {ticket.ticket_number} excluído.')
        next_url = request.POST.get('next', '').strip()
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return redirect(next_url)
        return redirect('tickets:list')


class SLAConfigView(SupervisorRequiredMixin, View):
    """Tela única que exibe e salva todas as prioridades de SLA de uma vez."""
    template_name = 'tickets/sla_config.html'

    # Ordem de exibição das prioridades
    PRIORITY_ORDER = [
        Ticket.CRITICAL,
        Ticket.HIGH,
        Ticket.MEDIUM,
        Ticket.LOW,
    ]

    def _get_sla_map(self):
        existing = {s.priority: s for s in SLAConfig.objects.all()}
        result = []
        for priority in self.PRIORITY_ORDER:
            result.append(existing.get(priority) or SLAConfig(
                priority=priority,
                resolution_hours=0,
                is_active=True,
            ))
        return result

    def get(self, request):
        from .forms import SLAConfigForm
        slas = self._get_sla_map()
        forms = [SLAConfigForm(instance=sla, prefix=sla.priority) for sla in slas]
        return render(request, self.template_name, {'sla_forms': zip(slas, forms)})

    def post(self, request):
        from .forms import SLAConfigForm
        from django.shortcuts import render as _render
        slas = self._get_sla_map()
        forms = [SLAConfigForm(request.POST, instance=sla, prefix=sla.priority) for sla in slas]
        if all(f.is_valid() for f in forms):
            for f in forms:
                f.save()
            messages.success(request, 'Configurações de SLA salvas com sucesso.')
            return redirect('tickets:sla_config')
        return _render(request, self.template_name, {'sla_forms': zip(slas, forms)})


def _location_list_context(request, form=None, open_modal=False, edit_pk=None):
    return {
        'locations': Location.objects.order_by('name'),
        'location_form': form or LocationForm(),
        'open_modal': open_modal,
        'edit_pk': edit_pk,
    }


def _device_list_context(request, form=None, open_modal=False, edit_pk=None):
    return {
        'devices': Device.objects.order_by('name'),
        'device_form': form or DeviceForm(),
        'open_modal': open_modal,
        'edit_pk': edit_pk,
    }


class LocationListView(SupervisorRequiredMixin, View):
    def get(self, request):
        return render(request, 'tickets/location_list.html', _location_list_context(request))


class LocationCreateView(SupervisorRequiredMixin, View):
    def post(self, request):
        form = LocationForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Localização cadastrada com sucesso.')
            return redirect('tickets:location_list')
        return render(request, 'tickets/location_list.html',
                      _location_list_context(request, form=form, open_modal=True))


class LocationUpdateView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        location = get_object_or_404(Location, pk=pk)
        form = LocationForm(request.POST, instance=location)
        if form.is_valid():
            form.save()
            messages.success(request, 'Localização atualizada.')
            return redirect('tickets:location_list')
        return render(request, 'tickets/location_list.html',
                      _location_list_context(request, form=form, open_modal=True, edit_pk=pk))


class LocationDeleteView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        location = get_object_or_404(Location, pk=pk)
        name = location.name
        location.delete()
        messages.success(request, f'Localização "{name}" removida.')
        return redirect('tickets:location_list')


class DeviceListView(SupervisorRequiredMixin, View):
    def get(self, request):
        return render(request, 'tickets/device_list.html', _device_list_context(request))


class DeviceCreateView(SupervisorRequiredMixin, View):
    def post(self, request):
        form = DeviceForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Dispositivo cadastrado com sucesso.')
            return redirect('tickets:device_list')
        return render(request, 'tickets/device_list.html',
                      _device_list_context(request, form=form, open_modal=True))


class DeviceUpdateView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        device = get_object_or_404(Device, pk=pk)
        form = DeviceForm(request.POST, instance=device)
        if form.is_valid():
            form.save()
            messages.success(request, 'Dispositivo atualizado.')
            return redirect('tickets:device_list')
        return render(request, 'tickets/device_list.html',
                      _device_list_context(request, form=form, open_modal=True, edit_pk=pk))


class DeviceDeleteView(SupervisorRequiredMixin, View):
    def post(self, request, pk):
        device = get_object_or_404(Device, pk=pk)
        name = device.name
        device.delete()
        messages.success(request, f'Dispositivo "{name}" removido.')
        return redirect('tickets:device_list')


@method_decorator(csrf_exempt, name='dispatch')
class TicketCreateApiView(View):
    http_method_names = ['post']

    def post(self, request, *args, **kwargs):
        try:
            payload = json.loads(request.body or b'{}')
            location_value = payload.get('location_id', payload.get('location', ''))
            device_value = payload.get('device_id', payload.get('device', ''))

            form_data = {
                'matricula': str(payload.get('matricula', '')).strip(),
                'requester_name': str(payload.get('requester_name', '')).strip(),
                'title': str(payload.get('title', '')).strip(),
                'description': str(payload.get('description', '')).strip(),
                'category': str(payload.get('category', Ticket.OTHER)).strip() or Ticket.OTHER,
                'area': str(payload.get('area', '')).strip(),
                'priority': str(payload.get('priority', Ticket.MEDIUM)).strip() or Ticket.MEDIUM,
                'location': location_value,
                'device': device_value,
                'asset_tag': str(payload.get('asset_tag', '')).strip(),
            }

            if form_data['location'] and not str(form_data['location']).strip().isdigit():
                location = Location.objects.filter(name__iexact=str(form_data['location']).strip(), is_active=True).first()
                form_data['location'] = location.pk if location else ''

            if not form_data['location']:
                location_name = str(payload.get('location_name', '')).strip()
                if location_name:
                    location = Location.objects.filter(name__iexact=location_name, is_active=True).first()
                    form_data['location'] = location.pk if location else ''

            if form_data['device'] and not str(form_data['device']).strip().isdigit():
                device = Device.objects.filter(name__iexact=str(form_data['device']).strip(), is_active=True).first()
                form_data['device'] = device.pk if device else ''

            if not form_data['device']:
                device_name = str(payload.get('device_name', '')).strip()
                if device_name:
                    device = Device.objects.filter(name__iexact=device_name, is_active=True).first()
                    form_data['device'] = device.pk if device else ''

            form = TicketSubmitForm(form_data)
            if not form.is_valid():
                return JsonResponse({'error': 'validation_error', 'errors': form.errors}, status=400)

            ticket = create_ticket_from_submission(
                form,
                requester_data={
                    'email': str(payload.get('requester_email', '')).strip(),
                    'phone': str(payload.get('requester_phone', '')).strip(),
                    'whatsapp_phone': str(payload.get('requester_whatsapp_phone', '')).strip(),
                },
            )
            if ticket is None:
                return JsonResponse({'error': 'validation_error', 'errors': form.errors}, status=400)

            return JsonResponse(
                {
                    'status': 'created',
                    'ticket': {
                        'id': ticket.id,
                        'ticket_number': ticket.ticket_number,
                        'title': ticket.title,
                        'status': ticket.status,
                        'priority': ticket.priority,
                        'category': ticket.category,
                        'area': ticket.area,
                        'asset_tag': ticket.asset_tag,
                        'requester_id': ticket.requester_id,
                        'location_id': ticket.location_id,
                        'device_id': ticket.device_id,
                    },
                },
                status=201,
            )
        except json.JSONDecodeError:
            return JsonResponse({'error': 'invalid_json'}, status=400)
        except Exception as exc:
            logger.exception('Unexpected error while creating ticket via API')
            return JsonResponse(
                {
                    'error': 'internal_error',
                    'detail': str(exc),
                },
                status=500,
            )


class TicketNotificationsPollView(TechnicianRequiredMixin, View):
    """Retorna chamados abertos desde o timestamp informado (para notificações do navegador)."""
    http_method_names = ['get']

    def get(self, request):
        since_str = request.GET.get('since', '')
        from django.utils.dateparse import parse_datetime
        since = parse_datetime(since_str) if since_str else None
        if since is None:
            # Sem referência: retorna vazio (apenas inicializa o timestamp no cliente)
            return JsonResponse({'tickets': [], 'server_time': timezone.now().isoformat()})

        new_tickets = (
            Ticket.objects
            .filter(created_at__gt=since, is_hidden=False)
            .order_by('created_at')
            .values('id', 'ticket_number', 'title', 'priority', 'created_at')
        )
        results = [
            {
                'id': t['id'],
                'ticket_number': t['ticket_number'],
                'title': t['title'],
                'priority': t['priority'],
                'created_at': t['created_at'].isoformat(),
            }
            for t in new_tickets
        ]
        return JsonResponse({'tickets': results, 'server_time': timezone.now().isoformat()})


class WhatsAppWebhookView(View):
    http_method_names = ['get', 'post']

    def get(self, request, *args, **kwargs):
        mode = request.GET.get('hub.mode')
        verify_token = request.GET.get('hub.verify_token')
        challenge = request.GET.get('hub.challenge', '')

        if mode == 'subscribe' and verify_token == settings.WHATSAPP_VERIFY_TOKEN:
            return HttpResponse(challenge)
        return HttpResponse('Forbidden', status=403)

    def post(self, request, *args, **kwargs):
        try:
            payload = json.loads(request.body or b'{}')
        except json.JSONDecodeError:
            return JsonResponse({'status': 'invalid_json'}, status=400)

        processed_messages = 0
        for incoming_message in extract_whatsapp_messages(payload):
            reply = process_incoming_whatsapp_message(
                phone_number=incoming_message['from'],
                text=incoming_message['text'],
                profile_name=incoming_message.get('profile_name', ''),
            )
            send_whatsapp_text_message(incoming_message['from'], reply)
            processed_messages += 1

        return JsonResponse(
            {
                'status': 'received',
                'object': payload.get('object'),
                'processed_messages': processed_messages,
            },
            status=200,
        )
