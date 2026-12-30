import datetime
import http
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.core.paginator import Paginator
from django.db.models import Count, F, Max, OuterRef, Prefetch, Q, Subquery
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_GET, require_http_methods
from django.views.generic import DetailView, ListView
from django.views.generic.edit import CreateView
from openpyxl import Workbook

from .calls import (
    ALLOWED_ORDER_BY,
    FOCUS_TYPES,
    ORDER_ASC,
    ORDER_DESC,
    ORDER_DONATORE,
    ORDER_PROSSIMA,
    ORDER_ULTIMA,
    ULTIMO_MAI,
    eligible_today,
    exclude_called_recently,
    parse_focus_type,
    parse_hide_days,
    parse_order_by,
    parse_order_direction,
    parse_ultimo,
)
from .forms import DonazioneForm
from .functions import get_database_json, get_dati_statistici, get_elenco_soci_xls
from .models import CallLog, Donatore, Donazione, Sesso, Sezione, StatoDonatore


def avis_user_check(user):
    return user.is_staff


@require_GET
@user_passes_test(avis_user_check)
def index(request):
    return redirect("donatori")


@method_decorator(user_passes_test(avis_user_check), name="dispatch")
class DonatoreListView(ListView):
    paginate_by = 10
    model = Donatore

    extra_context = {}

    def get_template_names(self):
        stampa = self.request.GET.get("stampa")
        if stampa in ("elenco", "benemerenze", "emails", "etichette"):
            return [f"avis/donatore_list_{stampa}.html"]
        else:
            return super().get_template_names()

    def get_paginate_by(self, queryset):
        stampa = self.request.GET.get("stampa")
        if stampa:
            return 0
        default_paginate_by = super().get_paginate_by(queryset)
        paginate_by = self.request.GET.get("paginate_by", "")
        if paginate_by.isdigit():
            return min(int(paginate_by), settings.MAX_PAGINATE_BY)
        return default_paginate_by

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        sessi = Sesso.objects.all()
        sezioni = Sezione.objects.filter(utente=self.request.user)
        stati_donatore = StatoDonatore.objects.filter(
            Q(sezione__utente__isnull=True) | Q(sezione__utente=self.request.user)
        )

        get_copy = self.request.GET.copy()
        querystring = get_copy.pop("page", True) and get_copy.urlencode()
        skip_etichette = self.request.GET.get("skip_etichette", "0")
        if skip_etichette:
            skip_etichette = int(skip_etichette)

        context.update(
            {
                **self.extra_context,
                "sessi": sessi,
                "sezioni": sezioni,
                "stati_donatore": stati_donatore,
                "querystring": querystring,
                "skip_etichette_list": range(skip_etichette),
                "MAX_PAGINATE_BY": settings.MAX_PAGINATE_BY,
            }
        )
        context["filter_chips"] = self._filter_chips(context)
        context["reset_filters_query"] = (
            "only_stampa=1" if context.get("only_stampa") == "1" else ""
        )
        context["sort_urls"] = self._sort_urls(
            context.get("order_by") or "cognome,nome",
            context.get("order_by_direction") or "",
        )

        return context

    def _sort_urls(self, order_by, order_direction):
        params = self.request.GET.copy()
        params.pop("page", None)
        columns = {
            "donatore": "cognome,nome",
            "donazioni": "tot_donazioni,num_donazioni",
            "sesso": "sesso",
            "gruppo": "gruppo_sanguigno,rh",
            "indirizzo": "comune",
            "ultima": "ultima_donazione",
        }
        urls = {}
        for name, key in columns.items():
            query = params.copy()
            query["order_by"] = key
            if order_by == key:
                query["order_by_direction"] = "" if order_direction == "-" else "-"
            else:
                query["order_by_direction"] = ""
            urls[name] = query.urlencode()
        return urls

    def _filter_chips(self, context):
        params = self.request.GET.copy()
        params.pop("page", None)

        def query(**updates):
            q = params.copy()
            for key, value in updates.items():
                if value is None:
                    q.pop(key, None)
                elif isinstance(value, list):
                    q.setlist(key, [str(item) for item in value])
                    if not value:
                        q.pop(key, None)
                else:
                    q[key] = str(value)
            return q.urlencode()

        chips = []
        ricerca = context.get("ricerca")
        if ricerca:
            chips.append({"label": f"Ricerca: {ricerca}", "query": query(ricerca=None)})

        stato_ids = list(context.get("stato_donatore_ids") or [])
        stati = {stato.id: stato.descrizione for stato in context["stati_donatore"]}
        for stato_id in stato_ids:
            remaining = [item for item in stato_ids if item != stato_id]
            chips.append(
                {
                    "label": f"Stato: {stati.get(stato_id, stato_id)}",
                    "query": query(
                        stato_donatore_ids=remaining,
                        stato_filter="1",
                    ),
                }
            )

        sezione_id = context.get("sezione_id")
        if sezione_id:
            sezione = next(
                (item for item in context["sezioni"] if item.id == sezione_id),
                None,
            )
            chips.append(
                {
                    "label": f"Sezione: {sezione.descrizione if sezione else sezione_id}",
                    "query": query(sezione_id=None),
                }
            )

        sesso_id = context.get("sesso_id")
        if sesso_id:
            sesso = next(
                (item for item in context["sessi"] if item.id == sesso_id),
                None,
            )
            chips.append(
                {
                    "label": f"Sesso: {sesso.descrizione if sesso else sesso_id}",
                    "query": query(sesso_id=None),
                }
            )

        filter_labels = {
            "email": "Con email",
            "no_email": "Senza email",
            "cell": "Con cellulare",
            "no_cell": "Senza cellulare",
        }
        filter_donatori = context.get("filter_donatori")
        if filter_donatori:
            chips.append(
                {
                    "label": filter_labels.get(filter_donatori, filter_donatori),
                    "query": query(filter_donatori=None),
                }
            )

        advanced = [
            ("data_iscrizione_dal", "Iscrizione dal"),
            ("data_iscrizione_al", "Iscrizione al"),
            ("data_nascita_dal", "Nascita dal"),
            ("data_nascita_al", "Nascita al"),
            ("gruppo_sanguigno", "Gruppo"),
            ("rh", "Rh"),
            ("fenotipo", "Fenotipo"),
            ("kell", "Kell"),
            ("data_donazione_dal", "Donazioni dal"),
            ("data_donazione_al", "Donazioni al"),
            ("show_donazioni_anno", "Donazioni anno"),
            ("benemerenze_da", "Benemerenze da"),
            ("benemerenze_a", "Benemerenze a"),
            ("comune", "Comune"),
            ("provincia", "Prov."),
            ("cap", "CAP"),
            ("cap_diverso", "Non CAP"),
        ]
        for key, label in advanced:
            value = context.get(key)
            if value not in (None, ""):
                chips.append(
                    {"label": f"{label}: {value}", "query": query(**{key: None})}
                )

        return chips

    def get_queryset(self):
        qs = super().get_queryset()
        anno_corrente = timezone.now().year

        donatore_id = self.request.GET.get("donatore_id", None)
        ricerca = self.request.GET.get("ricerca", None)
        sezione_id = self.request.GET.get("sezione_id", None)
        if sezione_id:
            sezione_id = int(sezione_id)
        only_stampa = self.request.GET.get("only_stampa", "0") == "1"
        stato_filter_submitted = "stato_filter" in self.request.GET
        stato_donatore_ids = [
            int(stato_donatore_id)
            for stato_donatore_id in self.request.GET.getlist("stato_donatore_ids")
            if stato_donatore_id.isdigit()
        ]
        # Default Attivo only on the main list. Elenco stampa and an explicit
        # form submit with no checkboxes mean "all statuses".
        if not stato_filter_submitted and not stato_donatore_ids and not only_stampa:
            stato_attivo = StatoDonatore.objects.filter(codice="Attivo").first()
            if stato_attivo:
                stato_donatore_ids = [stato_attivo.pk]
        sesso_id = self.request.GET.get("sesso_id", None)
        if sesso_id:
            sesso_id = int(sesso_id)
        data_nascita_dal = self.request.GET.get("data_nascita_dal", "")
        if data_nascita_dal:
            data_nascita_dal = datetime.date.fromisoformat(data_nascita_dal)
        data_nascita_al = self.request.GET.get("data_nascita_al", "")
        if data_nascita_al:
            data_nascita_al = datetime.date.fromisoformat(data_nascita_al)
        data_iscrizione_dal = self.request.GET.get("data_iscrizione_dal", "")
        if data_iscrizione_dal:
            data_iscrizione_dal = datetime.date.fromisoformat(data_iscrizione_dal)
        data_iscrizione_al = self.request.GET.get("data_iscrizione_al", "")
        if data_iscrizione_al:
            data_iscrizione_al = datetime.date.fromisoformat(data_iscrizione_al)
        gruppo_sanguigno = self.request.GET.get("gruppo_sanguigno", None)
        rh = self.request.GET.get("rh", None)
        fenotipo = self.request.GET.get("fenotipo", None)
        kell = self.request.GET.get("kell", None)
        data_donazione_dal = self.request.GET.get("data_donazione_dal", None)
        if data_donazione_dal:
            data_donazione_dal = datetime.date.fromisoformat(data_donazione_dal)
        data_donazione_al = self.request.GET.get("data_donazione_al", None)
        if data_donazione_al:
            data_donazione_al = datetime.date.fromisoformat(data_donazione_al)
        show_donazioni_anno = self.request.GET.get("show_donazioni_anno", None)
        if show_donazioni_anno:
            show_donazioni_anno = int(show_donazioni_anno)
        benemerenze_da = self.request.GET.get("benemerenze_da", None)
        if benemerenze_da:
            benemerenze_da = int(benemerenze_da)
        benemerenze_a = self.request.GET.get("benemerenze_a", None)
        if benemerenze_a:
            benemerenze_a = int(benemerenze_a)
        cap = self.request.GET.get("cap", None)
        cap_diverso = self.request.GET.get("cap_diverso", None)
        filter_donatori = self.request.GET.get("filter_donatori", "")
        comune = self.request.GET.get("comune", None)
        provincia = self.request.GET.get("provincia", None)
        show_privacy_check = self.request.GET.get("show_privacy_check", False)
        show_n_donazioni = self.request.GET.get("show_n_donazioni", None)
        if show_n_donazioni:
            show_n_donazioni = int(show_n_donazioni)
        order_by_str = self.request.GET.get("order_by", "cognome,nome")
        if order_by_str not in settings.ALLOWED_ORDER_BY:
            order_by_str = "cognome,nome"
        order_by_direction = self.request.GET.get("order_by_direction", "")
        if order_by_direction not in settings.ALLOWED_ORDER_DIRECTIONS:
            order_by_direction = ""
        order_by = [order_by_direction + o for o in order_by_str.split(",")]
        if "cognome" not in order_by:
            order_by.append("cognome")
            order_by.append("nome")

        qs = (
            qs.select_related("sesso", "sezione", "stato_donatore")
            .prefetch_related(
                Prefetch(
                    "donazioni",
                    queryset=Donazione.objects.order_by("-data_donazione"),
                ),
            )
            .filter(sezione__utente=self.request.user)
        )

        if donatore_id:
            qs = qs.filter(id=donatore_id)
        if ricerca:
            qs = qs.filter(
                Q(num_tessera_avis__icontains=ricerca)
                | Q(num_tessera_ct__icontains=ricerca)
                | Q(cognome__icontains=ricerca)
                | Q(nome__icontains=ricerca)
            )
        if sezione_id:
            qs = qs.filter(sezione_id=sezione_id)
        if stato_donatore_ids:
            qs = qs.filter(stato_donatore_id__in=stato_donatore_ids)
        if sesso_id:
            qs = qs.filter(sesso_id=sesso_id)
        if data_nascita_dal:
            qs = qs.filter(data_nascita__gte=data_nascita_dal)
        if data_nascita_al:
            qs = qs.filter(data_nascita__lte=data_nascita_al)
        if data_iscrizione_dal:
            qs = qs.filter(data_iscrizione__gte=data_iscrizione_dal)
        if data_iscrizione_al:
            qs = qs.filter(data_iscrizione__lte=data_iscrizione_al)
        if gruppo_sanguigno:
            qs = qs.filter(gruppo_sanguigno=gruppo_sanguigno)
        if rh:
            qs = qs.filter(rh=rh)
        if fenotipo:
            qs = qs.filter(fenotipo=fenotipo)
        if kell:
            qs = qs.filter(kell=kell)
        if data_donazione_dal:
            qs = qs.filter(donazioni__data_donazione__gte=data_donazione_dal)
        if data_donazione_al:
            qs = qs.filter(donazioni__data_donazione__lte=data_donazione_al)
        if benemerenze_da:
            qs = qs.filter(num_benemerenze_consegnate__gte=benemerenze_da)
        if benemerenze_a:
            qs = qs.filter(num_benemerenze_consegnate__lte=benemerenze_a)
        if cap:
            qs = qs.filter(cap__icontains=cap)
        if cap_diverso:
            qs = qs.exclude(cap__icontains=cap_diverso)
        if filter_donatori == "email":
            qs = qs.exclude(email="")
        elif filter_donatori == "no_email":
            qs = qs.filter(email="")
        elif filter_donatori == "cell":
            qs = qs.exclude(cellulare="")
        elif filter_donatori == "no_cell":
            qs = qs.filter(cellulare="")
        if comune:
            qs = qs.filter(comune__iexact=comune)
        if provincia:
            qs = qs.filter(provincia__iexact=provincia)
        if only_stampa:
            qs = qs.filter(stampa_donatore=True)

        qs = qs.annotate(
            num_donazioni=Count("donazioni", distinct=True),
            tot_donazioni=Count("donazioni", distinct=True) + F("donazioni_pregresse"),
            ultima_donazione=Max("donazioni__data_donazione"),
            donazioni_periodo=Subquery(
                Donazione.objects.filter(
                    donatore=OuterRef("pk"),
                    data_donazione__year=show_donazioni_anno or anno_corrente,
                )
                .values("donatore")
                .annotate(num_donazioni=Count("id"))
                .values("num_donazioni")
            ),
        )
        qs = qs.order_by(*order_by)

        page = self.request.GET.get("page", 1)
        paginate_by = self.get_paginate_by(qs)
        page_range = None
        if paginate_by:
            page_range = self.get_paginator(qs, paginate_by).get_elided_page_range(
                number=page
            )

        self.extra_context = {
            "ricerca": ricerca or "",
            "sezione_id": sezione_id or "",
            "stato_donatore_ids": stato_donatore_ids or [],
            "sesso_id": sesso_id or "",
            "data_nascita_dal": (
                data_nascita_dal.isoformat() if data_nascita_dal else ""
            ),
            "data_nascita_al": data_nascita_al.isoformat() if data_nascita_al else "",
            "data_iscrizione_dal": (
                data_iscrizione_dal.isoformat() if data_iscrizione_dal else ""
            ),
            "data_iscrizione_al": (
                data_iscrizione_al.isoformat() if data_iscrizione_al else ""
            ),
            "gruppo_sanguigno": gruppo_sanguigno or "",
            "rh": rh or "",
            "fenotipo": fenotipo or "",
            "kell": kell or "",
            "data_donazione_dal": (
                data_donazione_dal.isoformat() if data_donazione_dal else ""
            ),
            "data_donazione_al": (
                data_donazione_al.isoformat() if data_donazione_al else ""
            ),
            "show_donazioni_anno": show_donazioni_anno,
            "benemerenze_da": benemerenze_da if benemerenze_da else "",
            "benemerenze_a": benemerenze_a if benemerenze_a else "",
            "cap": cap or "",
            "cap_diverso": cap_diverso or "",
            "filter_donatori": filter_donatori or "",
            "comune": comune or "",
            "provincia": provincia or "",
            "show_n_donazioni": show_n_donazioni or 0,
            "show_privacy_check": show_privacy_check,
            "show_advanced": bool(
                data_iscrizione_dal
                or data_iscrizione_al
                or data_nascita_dal
                or data_nascita_al
                or gruppo_sanguigno
                or rh
                or fenotipo
                or kell
                or data_donazione_dal
                or data_donazione_al
                or show_donazioni_anno
                or benemerenze_da
                or benemerenze_a
                or comune
                or provincia
                or cap
                or cap_diverso
                or filter_donatori
            ),
            "paginate_by": paginate_by,
            "page_range": page_range,
            "order_by": order_by_str,
            "order_by_direction": order_by_direction,
            "only_stampa": "1" if only_stampa else "",
        }

        return qs


@method_decorator(user_passes_test(avis_user_check), name="dispatch")
class DonatoreDetailView(DetailView):
    model = Donatore

    def get_queryset(self):
        qs = super().get_queryset()
        qs = (
            qs.select_related("sesso", "sezione", "stato_donatore")
            .prefetch_related(
                Prefetch(
                    "donazioni",
                    queryset=Donazione.objects.order_by("-data_donazione"),
                ),
            )
            .filter(sezione__utente=self.request.user)
        )
        return qs


@require_http_methods(["POST"])
@user_passes_test(avis_user_check)
def donatore_add_stampa(request, pk):
    donatore = get_object_or_404(Donatore, pk=pk, sezione__utente=request.user)
    donatore.stampa_donatore = True
    donatore.save()
    return HttpResponse(status=http.HTTPStatus.NO_CONTENT)


@require_http_methods(["POST"])
@user_passes_test(avis_user_check)
def donatore_remove_stampa(request, pk=None):
    if pk:
        donatore = get_object_or_404(Donatore, pk=pk, sezione__utente=request.user)
        donatore.stampa_donatore = False
        donatore.save()
        return HttpResponse(status=http.HTTPStatus.NO_CONTENT)
    else:
        Donatore.objects.filter(
            stampa_donatore=True, sezione__utente=request.user
        ).update(stampa_donatore=False)
        return redirect("donatori")


@require_http_methods(["POST"])
@user_passes_test(avis_user_check)
def donatore_check_privacy(request, pk):
    donatore = get_object_or_404(Donatore, pk=pk, sezione__utente=request.user)
    donatore.check_privacy = True
    donatore.check_privacy_date = timezone.now().date()
    donatore.save()
    return HttpResponse(status=http.HTTPStatus.NO_CONTENT)


@require_http_methods(["POST"])
@user_passes_test(avis_user_check)
def donatore_uncheck_privacy(request, pk):
    donatore = get_object_or_404(Donatore, pk=pk, sezione__utente=request.user)
    donatore.check_privacy = False
    donatore.check_privacy_date = None
    donatore.save()
    return HttpResponse(status=http.HTTPStatus.NO_CONTENT)


@method_decorator(user_passes_test(avis_user_check), name="dispatch")
class DonazioneCreateView(CreateView):
    model = Donazione
    form_class = DonazioneForm

    def get_success_url(self) -> str:
        return reverse_lazy("donatore", kwargs={"pk": self.object.donatore.pk})

    def get_initial(self) -> dict[str, Any]:
        return {
            "tipo_donazione": Donazione.TipoDonazione.SANGUE_INTERO,
            "data_donazione": timezone.now().date(),
        }

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context_data = super().get_context_data(**kwargs)
        donatore = get_object_or_404(
            Donatore, pk=self.kwargs["pk"], sezione__utente=self.request.user
        )
        context_data.update(
            {
                "donatore": donatore,
            }
        )
        return context_data

    def form_valid(self, form):
        get_object_or_404(
            Donatore, pk=self.kwargs["pk"], sezione__utente=self.request.user
        )
        form.instance.donatore_id = self.kwargs["pk"]
        if Donazione.objects.filter(
            donatore_id=self.kwargs["pk"],
            data_donazione=form.instance.data_donazione,
        ).exists():
            form.add_error(
                "data_donazione", "Esiste già una donazione per questa data."
            )
            return self.form_invalid(form)
        response = super().form_valid(form)
        messages.success(self.request, "Donazione aggiunta.")
        return response


CALL_LIST_PAGE_SIZE = 10


def _chiama_oggi_query(request_data):
    params = {}
    tipo = request_data.get("tipo")
    if tipo:
        params["tipo"] = tipo
    gruppo = (request_data.get("gruppo") or "").strip()
    if gruppo:
        params["gruppo"] = gruppo
    rh = (request_data.get("rh") or "").strip()
    if rh:
        params["rh"] = rh
    ultimo = parse_ultimo(request_data.get("ultimo"))
    if ultimo:
        params["ultimo"] = ultimo
    order_by = parse_order_by(request_data.get("order_by"))
    if order_by != ORDER_PROSSIMA:
        params["order_by"] = order_by
    order_direction = parse_order_direction(request_data.get("order_by_direction"))
    if order_direction == ORDER_DESC:
        params["order_by_direction"] = ORDER_DESC
    hide_days = parse_hide_days(request_data.get("nascondi_giorni"))
    if hide_days != 1:
        params["nascondi_giorni"] = str(hide_days)
    paginate_by = request_data.get("paginate_by", "")
    if paginate_by.isdigit() and int(paginate_by) != CALL_LIST_PAGE_SIZE:
        params["paginate_by"] = str(min(int(paginate_by), settings.MAX_PAGINATE_BY))
    return params


def _query_with_order(query, order_by, direction=ORDER_ASC):
    params = {
        key: value
        for key, value in query.items()
        if key not in ("order_by", "order_by_direction")
    }
    if order_by != ORDER_PROSSIMA:
        params["order_by"] = order_by
    if direction == ORDER_DESC:
        params["order_by_direction"] = ORDER_DESC
    return urlencode(params)


@require_http_methods(["GET"])
@user_passes_test(avis_user_check)
def chiama_oggi(request):
    focus_type = parse_focus_type(request.GET.get("tipo"))
    gruppo = request.GET.get("gruppo", "").strip()
    rh = request.GET.get("rh", "").strip()
    ultimo = parse_ultimo(request.GET.get("ultimo"))
    order_by = parse_order_by(request.GET.get("order_by"))
    order_direction = parse_order_direction(request.GET.get("order_by_direction"))
    hide_days = parse_hide_days(request.GET.get("nascondi_giorni"))
    print_mode = request.GET.get("stampa") == "1"
    rows = eligible_today(
        request.user,
        focus_type,
        gruppo=gruppo,
        rh=rh,
        ultimo=ultimo,
        order_by=order_by,
        order_direction=order_direction,
    )
    hidden_chiamati_count = 0
    if hide_days and ultimo != CallLog.Result.CALLED:
        rows, hidden_chiamati_count = exclude_called_recently(rows, hide_days)
    query = _chiama_oggi_query(request.GET)
    page_obj = None
    page_range = None
    if print_mode:
        page_rows = rows
    else:
        paginate_by = request.GET.get("paginate_by", "")
        if paginate_by.isdigit():
            page_size = min(max(int(paginate_by), 1), settings.MAX_PAGINATE_BY)
        else:
            page_size = CALL_LIST_PAGE_SIZE
        paginator = Paginator(rows, page_size)
        page_obj = paginator.get_page(request.GET.get("page", 1))
        page_range = paginator.get_elided_page_range(number=page_obj.number)
        page_rows = page_obj.object_list
    return render(
        request,
        "avis/call_list.html",
        {
            "rows": page_rows,
            "row_count": len(rows),
            "page_obj": page_obj,
            "page_range": page_range,
            "focus_type": focus_type,
            "gruppo": gruppo,
            "rh": rh,
            "ultimo": ultimo,
            "nascondi_giorni": hide_days,
            "hidden_chiamati_count": hidden_chiamati_count,
            "paginate_by": page_obj.paginator.per_page
            if page_obj
            else CALL_LIST_PAGE_SIZE,
            "MAX_PAGINATE_BY": settings.MAX_PAGINATE_BY,
            "order_by": order_by,
            "order_by_direction": order_direction,
            "order_choices": (
                (ORDER_PROSSIMA, "Può donare dal"),
                (ORDER_DONATORE, "Donatore"),
                (ORDER_ULTIMA, "Ultima donazione"),
            ),
            "ultimo_choices": (
                ("", "Tutti"),
                (ULTIMO_MAI, "Mai chiamato"),
                (CallLog.Result.CALLED, "Chiamato"),
                (CallLog.Result.NO_ANSWER, "Non risponde"),
                (CallLog.Result.CALL_BACK, "Richiamare"),
            ),
            "type_choices": [
                (value, label)
                for value, label in Donazione.TipoDonazione.choices
                if value in FOCUS_TYPES
            ],
            "print_mode": print_mode,
            "querystring": urlencode(query),
            "sort_urls": {
                key: _query_with_order(
                    query,
                    key,
                    ORDER_ASC
                    if order_by != key
                    else (ORDER_ASC if order_direction == ORDER_DESC else ORDER_DESC),
                )
                for key in ALLOWED_ORDER_BY
            },
        },
    )


@require_http_methods(["POST"])
@user_passes_test(avis_user_check)
def call_log_create(request, pk):
    donatore = get_object_or_404(Donatore, pk=pk, sezione__utente=request.user)
    result = request.POST.get("result")
    if result not in CallLog.Result.values:
        messages.error(request, "Esito chiamata non valido.")
        return redirect("chiama-oggi")
    focus_type = parse_focus_type(request.POST.get("tipo"))
    CallLog.objects.create(
        donatore=donatore,
        result=result,
        note=(request.POST.get("note") or "").strip(),
        focus_type=focus_type,
        created_by=request.user,
    )
    messages.success(
        request, f"Chiamata annotata per {donatore.cognome} {donatore.nome}."
    )
    query = _chiama_oggi_query(request.POST)
    url = reverse("chiama-oggi")
    if query:
        return redirect(f"{url}?{urlencode(query)}")
    return redirect(url)


@require_http_methods(["GET"])
@user_passes_test(avis_user_check)
def dati_statistici(request):
    anno_corrente = timezone.now().year
    anno_prima_donazione = anno_corrente
    prima_donazione = Donazione.objects.order_by("data_donazione").first()
    if prima_donazione:
        anno_prima_donazione = prima_donazione.data_donazione.year

    anno_filtro = int(request.GET.get("anno", anno_corrente - 1))

    dati_statistici = get_dati_statistici(request.user, anno_filtro)

    dati_statistici.update(
        {
            "anni": [a for a in range(anno_prima_donazione, anno_corrente + 1)],
            "anno_filtro": anno_filtro,
        }
    )
    return render(request, "avis/dati_statistici.html", context=dati_statistici)


@require_http_methods(["GET"])
@user_passes_test(avis_user_check)
def export_elenco_soci(request):
    wb: Workbook = get_elenco_soci_xls(request.user)
    with NamedTemporaryFile() as tmp:
        wb.save(tmp.name)
        tmp.seek(0)
        stream = tmp.read()
        response = HttpResponse(stream)
        response["Content-Disposition"] = 'attachment; filename="Elenco soci.xlsx"'
        return response


@require_http_methods(["GET"])
@user_passes_test(lambda user: user.is_superuser)
def export_database_json(request):
    response = HttpResponse(get_database_json(), content_type="application/json")
    response["Content-Disposition"] = 'attachment; filename="gestione-donatori.json"'
    return response
