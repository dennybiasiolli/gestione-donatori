import json

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from avis.models import Donatore, Donazione

User = get_user_model()

pytestmark = pytest.mark.django_db


def test_unauthenticated_redirects_to_login(client):
    response = client.get(reverse("donatori"))
    assert response.status_code == 302
    assert "/accounts/login/" in response["Location"]


def test_index_redirects_to_donatori(client, staff_user, stato_attivo):
    client.force_login(staff_user)
    response = client.get(reverse("index"))
    assert response.status_code == 302
    assert response["Location"] == reverse("donatori")


def test_donatori_list_empty(client, staff_user, stato_attivo):
    client.force_login(staff_user)
    response = client.get(reverse("donatori"))
    assert response.status_code == 200
    assert list(response.context["object_list"]) == []
    assert "Nessun donatore corrisponde ai filtri" in response.content.decode()


def test_donatori_list_shows_donor(client, staff_user, donatore):
    client.force_login(staff_user)
    response = client.get(reverse("donatori"))
    assert response.status_code == 200
    assert donatore in response.context["object_list"]
    content = response.content.decode()
    assert "Stato: Attivo" in content
    assert "Stampa risultati" in content
    assert any(
        chip["label"] == "Stato: Attivo" for chip in response.context["filter_chips"]
    )
    assert "bi-caret-up-fill" in content
    assert "ordinato crescente" in content
    assert "sort_urls" in response.context


def test_donatori_list_sort_header_toggles_direction(client, staff_user, donatore):
    client.force_login(staff_user)
    response = client.get(
        reverse("donatori"),
        {"order_by": "ultima_donazione", "order_by_direction": "-"},
    )
    assert response.status_code == 200
    html = response.content.decode()
    assert "bi-caret-down-fill" in html
    assert "ordinato decrescente" in html


def test_donatore_detail(client, staff_user, donatore):
    client.force_login(staff_user)
    response = client.get(reverse("donatore", kwargs={"pk": donatore.pk}))
    assert response.status_code == 200
    assert response.context["object"] == donatore
    assert "detail-back" in response.content.decode()


def test_add_donation_shows_success_message(client, staff_user, donatore):
    client.force_login(staff_user)
    response = client.post(
        reverse("donazione-create", kwargs={"pk": donatore.pk}),
        {
            "data_donazione": "2024-03-15",
            "tipo_donazione": Donazione.TipoDonazione.SANGUE_INTERO,
        },
        follow=True,
    )
    assert response.status_code == 200
    assert Donazione.objects.filter(donatore=donatore).exists()
    messages = [str(message) for message in response.context["messages"]]
    assert "Donazione aggiunta." in messages


def test_dati_statistici(client, staff_user):
    client.force_login(staff_user)
    response = client.get(reverse("dati-statistici"))
    assert response.status_code == 200
    html = response.content.decode()
    assert "Dati statistici" in html
    assert "this.form.submit()" in html
    assert "dati-statistici.js" not in html
    assert "handleAnnoChange" not in html


def test_dati_statistici_uses_anno_query_param(client, staff_user):
    from django.utils import timezone

    client.force_login(staff_user)
    anno = timezone.now().year
    response = client.get(reverse("dati-statistici"), {"anno": anno})
    assert response.status_code == 200
    assert response.context["anno_filtro"] == anno
    assert f'value="{anno}" selected' in response.content.decode()


def test_elenco_stampa_nav_count(client, staff_user, donatore):
    donatore.stampa_donatore = True
    donatore.save()
    client.force_login(staff_user)
    response = client.get(reverse("donatori"))
    assert response.context["elenco_stampa_count"] == 1


def test_donatori_list_defaults_to_attivo(
    client, staff_user, donatore, sezione, sesso_m, stato_inattivo
):
    inattivo = Donatore.objects.create(
        sezione=sezione,
        num_tessera_avis="002",
        cognome="Bianchi",
        nome="Luigi",
        sesso=sesso_m,
        stato_donatore=stato_inattivo,
    )
    client.force_login(staff_user)
    response = client.get(reverse("donatori"))
    object_list = list(response.context["object_list"])
    assert donatore in object_list
    assert inattivo not in object_list


def test_donatori_list_stato_filter_empty_means_all_statuses(
    client, staff_user, donatore, sezione, sesso_m, stato_inattivo
):
    inattivo = Donatore.objects.create(
        sezione=sezione,
        num_tessera_avis="002",
        cognome="Bianchi",
        nome="Luigi",
        sesso=sesso_m,
        stato_donatore=stato_inattivo,
    )
    client.force_login(staff_user)
    response = client.get(reverse("donatori"), {"stato_filter": "1"})
    object_list = list(response.context["object_list"])
    assert donatore in object_list
    assert inattivo in object_list


def test_add_and_remove_stampa_keep_donor_in_list(client, staff_user, donatore):
    client.force_login(staff_user)
    add_url = reverse("donatore-add-stampa", kwargs={"pk": donatore.pk})
    remove_url = reverse("donatore-remove-stampa", kwargs={"pk": donatore.pk})
    assert client.post(add_url).status_code == 204
    donatore.refresh_from_db()
    assert donatore.stampa_donatore is True
    assert client.post(remove_url).status_code == 204
    donatore.refresh_from_db()
    assert donatore.stampa_donatore is False


def test_privacy_toggle_does_not_require_get(client, staff_user, donatore):
    client.force_login(staff_user)
    check_url = reverse("donatore-check-privacy", kwargs={"pk": donatore.pk})
    uncheck_url = reverse("donatore-uncheck-privacy", kwargs={"pk": donatore.pk})
    assert client.post(check_url).status_code == 204
    donatore.refresh_from_db()
    assert donatore.check_privacy is True
    assert client.post(uncheck_url).status_code == 204
    donatore.refresh_from_db()
    assert donatore.check_privacy is False


def test_elenco_stampa_includes_inactive_donors(
    client, staff_user, donatore, sezione, sesso_m, stato_inattivo
):
    inattivo = Donatore.objects.create(
        sezione=sezione,
        num_tessera_avis="002",
        cognome="Bianchi",
        nome="Luigi",
        sesso=sesso_m,
        stato_donatore=stato_inattivo,
        stampa_donatore=True,
    )
    client.force_login(staff_user)
    response = client.get(reverse("donatori"), {"only_stampa": "1"})
    object_list = list(response.context["object_list"])
    assert inattivo in object_list
    assert donatore not in object_list
    assert "Elenco stampa" in response.content.decode()


@pytest.fixture
def superuser(db):
    return User.objects.create_superuser(
        username="testadmin", password="testpass", email="admin@test.com"
    )


def test_export_database_json_anonymous_redirects_to_login(client):
    response = client.get(reverse("export-database-json"))
    assert response.status_code == 302
    assert response["Location"].startswith(reverse("login"))


def test_export_database_json_staff_not_superuser_is_denied(
    client, staff_user, donatore
):
    client.force_login(staff_user)
    response = client.get(reverse("export-database-json"))
    assert response.status_code == 302
    assert response["Location"].startswith(reverse("login"))


def test_export_database_json_superuser_downloads_avis_data(
    client, superuser, donatore
):
    client.force_login(superuser)
    response = client.get(reverse("export-database-json"))
    assert response.status_code == 200
    assert response["Content-Type"] == "application/json"
    assert "attachment" in response["Content-Disposition"]
    assert ".json" in response["Content-Disposition"]
    data = json.loads(response.content)
    models = {item["model"] for item in data}
    assert "avis.donatore" in models
    assert any(
        item["model"] == "avis.donatore" and item["fields"]["cognome"] == "Rossi"
        for item in data
    )
    # users and password hashes are not part of the export
    assert not any(m.startswith("auth.") for m in models)


def test_export_database_json_rejects_post(client, superuser):
    client.force_login(superuser)
    response = client.post(reverse("export-database-json"))
    assert response.status_code == 405
