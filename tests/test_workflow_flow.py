from __future__ import annotations

from io import BytesIO
from urllib.parse import urlencode

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from doksio.accounts.models import (
    Notification,
    TenantMembership,
    TenantRole,
    UserProfile,
)
from doksio.accounts.services import EnsureDefaultTenantRoles
from doksio.audit.models import AuditEvent
from doksio.documents.models import Document, DocumentMetadataField
from doksio.documents.policies import filter_documents_for_user
from doksio.documents.services import (
    AddDocumentRelation,
    CreateDocumentFromUpload,
    CreateDocumentSpace,
)
from doksio.tenancy.models import Tenant
from doksio.workflows.forms import StartWorkflowForm
from doksio.workflows.models import (
    WorkflowInstance,
    WorkflowStep,
    WorkflowTask,
    WorkflowTemplate,
)
from doksio.workflows.policies import (
    can_complete_workflow_task,
    filter_workflow_tasks_for_user,
)
from doksio.workflows.services import (
    CompleteWorkflowTask,
    CreateWorkflowStep,
    CreateWorkflowTemplate,
    StartMatchingWorkflowsForDocument,
    StartWorkflowForDocument,
    UpdateWorkflowStep,
)


def _create_document(tenant, space, title="Invoice 4711"):
    document, _document_file = CreateDocumentFromUpload(
        tenant=tenant,
        title=title,
        space=space,
        file_obj=BytesIO(f"invoice content {space.path} {title}".encode()),
        original_filename=f"{title}.pdf",
        content_type="application/pdf",
    ).execute()
    return document


@pytest.mark.django_db
@pytest.mark.parametrize("has_einvoice", [False, True])
def test_step_conditions_at_start_and_after_completion(has_einvoice, client):
    tenant = Tenant.objects.create(name="Acme", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    document = _create_document(tenant, space)
    if has_einvoice:
        document.einvoice_data = {"invoice_number": "4711"}
        document.save(update_fields=["einvoice_data"])
    actor = get_user_model().objects.create_superuser(username="admin")
    template = CreateWorkflowTemplate(
        tenant=tenant, name="Prüfen", slug="pruefen"
    ).execute()
    condition = WorkflowStep.Condition
    skipped = condition.WITHOUT_EINVOICE if has_einvoice else condition.WITH_EINVOICE
    matched = condition.WITH_EINVOICE if has_einvoice else condition.WITHOUT_EINVOICE
    steps = [
        CreateWorkflowStep(
            template=template, name=name, step_type="task",
            sort_order=order, condition=rule,
        ).execute()
        for order, (name, rule) in enumerate([
            ("Start überspringen", skipped),
            ("Format prüfen", matched),
            ("Mitte überspringen", skipped),
            ("Immer prüfen", condition.ALWAYS),
            ("Ende überspringen", skipped),
        ])
    ]
    instance = StartWorkflowForDocument(template=template, document=document).execute()
    for step in (steps[1], steps[3]):
        instance.refresh_from_db()
        assert instance.current_step_id == step.id
        task = instance.tasks.get(status=WorkflowTask.Status.OPEN)
        assert task.step_id == step.id
        CompleteWorkflowTask(task=task, actor=actor).execute()

    instance.refresh_from_db()
    assert instance.current_step_id is None
    assert instance.status == WorkflowInstance.Status.COMPLETED
    assert instance.tasks.count() == 2
    assert list(
        AuditEvent.objects.filter(event_type="workflow_step.skipped")
        .order_by("id").values_list("data__step_id", flat=True)
    ) == [steps[index].id for index in (0, 2, 4)]
    client.force_login(actor)
    response = client.get(
        reverse("documents:detail", args=[tenant.slug, document.id])
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert content.count("Workflow-Schritt übersprungen") == 3
    assert "Mitte überspringen" in content


@pytest.mark.django_db
def test_workflow_with_only_skipped_steps_completes_immediately():
    tenant = Tenant.objects.create(name="Acme", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant, name="Prüfen", slug="pruefen"
    ).execute()
    CreateWorkflowStep(
        template=template, name="E-Rechnung prüfen", step_type="approval",
        condition=WorkflowStep.Condition.WITH_EINVOICE,
    ).execute()

    instance = StartWorkflowForDocument(template=template, document=document).execute()

    assert instance.status == WorkflowInstance.Status.COMPLETED
    assert instance.completed_at is not None
    assert instance.current_step_id is None
    assert not instance.tasks.exists()
    assert AuditEvent.objects.filter(event_type="workflow_step.skipped").count() == 1


@pytest.mark.django_db
def test_start_workflow_creates_instance_and_first_task():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    step = CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type="approval",
        assigned_role=roles["member"],
    ).execute()

    instance = StartWorkflowForDocument(
        template=template,
        document=document,
    ).execute()

    task = WorkflowTask.objects.get(instance=instance)
    assert instance.status == WorkflowInstance.Status.RUNNING
    assert instance.current_step == step
    assert task.title == "Sachlich prüfen"
    assert task.assigned_role == roles["member"]
    assert AuditEvent.objects.filter(event_type="workflow_instance.started").exists()


@pytest.mark.django_db
def test_complete_workflow_task_advances_to_next_step_and_completes_instance():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    document = _create_document(tenant, space)
    user = get_user_model().objects.create_user(username="alice")
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type="task",
        sort_order=10,
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Freigeben",
        step_type="approval",
        sort_order=20,
    ).execute()
    instance = StartWorkflowForDocument(template=template, document=document).execute()
    first_task = instance.tasks.get(status=WorkflowTask.Status.OPEN)

    CompleteWorkflowTask(task=first_task, actor=user).execute()

    instance.refresh_from_db()
    first_task.refresh_from_db()
    second_task = instance.tasks.get(status=WorkflowTask.Status.OPEN)
    assert first_task.status == WorkflowTask.Status.COMPLETED
    assert instance.status == WorkflowInstance.Status.RUNNING
    assert second_task.title == "Freigeben"

    CompleteWorkflowTask(task=second_task, actor=user).execute()

    instance.refresh_from_db()
    assert instance.status == WorkflowInstance.Status.COMPLETED
    assert instance.current_step is None
    assert AuditEvent.objects.filter(event_type="workflow_task.completed").count() == 2


@pytest.mark.django_db
def test_complete_metadata_step_auto_advances_when_fields_are_filled():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    metadata_field = DocumentMetadataField.objects.create(
        tenant=tenant,
        space=space,
        name="Kostenstelle",
        slug="kostenstelle",
    )
    document = _create_document(tenant, space)
    document.metadata = {"kostenstelle": "4711"}
    document.save(update_fields=["metadata", "updated_at"])
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Daten prüfen",
        step_type=WorkflowStep.StepType.COMPLETE_METADATA,
        required_metadata_fields=[metadata_field],
        sort_order=10,
    ).execute()
    next_step = CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type=WorkflowStep.StepType.TASK,
        sort_order=20,
    ).execute()

    instance = StartWorkflowForDocument(template=template, document=document).execute()

    instance.refresh_from_db()
    assert instance.current_step == next_step
    assert not WorkflowTask.objects.filter(title="Daten prüfen").exists()
    assert WorkflowTask.objects.filter(title="Sachlich prüfen").exists()
    assert AuditEvent.objects.filter(
        event_type="workflow_step.auto_completed",
    ).exists()


@pytest.mark.django_db
def test_complete_metadata_step_requires_selected_metadata_before_completion():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    metadata_field = DocumentMetadataField.objects.create(
        tenant=tenant,
        space=space,
        name="Kostenstelle",
        slug="kostenstelle",
    )
    document = _create_document(tenant, space)
    user = get_user_model().objects.create_user(username="alice")
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Daten vervollständigen",
        step_type=WorkflowStep.StepType.COMPLETE_METADATA,
        required_metadata_fields=[metadata_field],
        sort_order=10,
    ).execute()
    next_step = CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type=WorkflowStep.StepType.TASK,
        sort_order=20,
    ).execute()
    instance = StartWorkflowForDocument(template=template, document=document).execute()
    task = instance.tasks.get(status=WorkflowTask.Status.OPEN)

    with pytest.raises(ValueError, match="erforderlichen Metadaten"):
        CompleteWorkflowTask(task=task, actor=user).execute()

    document.metadata = {"kostenstelle": "4711"}
    document.save(update_fields=["metadata", "updated_at"])
    CompleteWorkflowTask(task=task, actor=user).execute()

    instance.refresh_from_db()
    assert instance.current_step == next_step
    assert WorkflowTask.objects.filter(title="Sachlich prüfen").exists()


@pytest.mark.django_db
def test_document_relation_step_auto_advances_when_relation_exists():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    source_space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    related_space = CreateDocumentSpace(tenant=tenant, name="Wareneingang").execute()
    document = _create_document(tenant, source_space, title="Rechnung")
    related_document = _create_document(tenant, related_space, title="Beleg")
    AddDocumentRelation(document=document, related_document=related_document).execute()
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Prüfung",
        slug="pruefung",
    ).execute()
    relation_step = CreateWorkflowStep(
        template=template,
        name="Dokument verknüpfen",
        step_type=WorkflowStep.StepType.REQUIRE_DOCUMENT_RELATION,
        required_related_document_spaces=[related_space],
        sort_order=10,
    ).execute()
    next_step = CreateWorkflowStep(
        template=template,
        name="Preis prüfen",
        step_type=WorkflowStep.StepType.TASK,
        sort_order=20,
    ).execute()

    instance = StartWorkflowForDocument(
        template=template,
        document=document,
    ).execute()

    assert instance.current_step == next_step
    assert not WorkflowTask.objects.filter(step=relation_step).exists()
    assert WorkflowTask.objects.filter(step=next_step).exists()
    assert AuditEvent.objects.filter(
        event_type="workflow_step.auto_completed",
        object_id=str(relation_step.id),
        data__reason="document_relation_satisfied",
    ).exists()


@pytest.mark.django_db
def test_document_relation_step_waits_and_completes_when_relation_is_added():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    source_space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    related_space = CreateDocumentSpace(tenant=tenant, name="Wareneingang").execute()
    document = _create_document(tenant, source_space, title="Rechnung")
    related_document = _create_document(tenant, related_space, title="Beleg")
    user = get_user_model().objects.create_user(username="alice")
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Prüfung",
        slug="pruefung",
    ).execute()
    relation_step = CreateWorkflowStep(
        template=template,
        name="Dokument verknüpfen",
        step_type=WorkflowStep.StepType.REQUIRE_DOCUMENT_RELATION,
        required_related_document_spaces=[related_space],
        sort_order=10,
    ).execute()
    next_step = CreateWorkflowStep(
        template=template,
        name="Preis prüfen",
        step_type=WorkflowStep.StepType.TASK,
        sort_order=20,
    ).execute()
    instance = StartWorkflowForDocument(
        template=template,
        document=document,
    ).execute()
    task = WorkflowTask.objects.get(step=relation_step)

    AddDocumentRelation(
        document=document,
        related_document=related_document,
        actor=user,
    ).execute()

    task.refresh_from_db()
    instance.refresh_from_db()
    assert task.status == WorkflowTask.Status.COMPLETED
    assert task.completed_by == user
    assert instance.current_step == next_step
    assert WorkflowTask.objects.filter(
        step=next_step,
        status=WorkflowTask.Status.OPEN,
    ).exists()


@pytest.mark.django_db
def test_complete_workflow_task_requires_comment_when_configured():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    document = _create_document(tenant, space)
    user = get_user_model().objects.create_user(username="alice")
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type="task",
        comment_policy=WorkflowStep.CommentPolicy.REQUIRED,
    ).execute()
    instance = StartWorkflowForDocument(template=template, document=document).execute()
    task = instance.tasks.get()

    with pytest.raises(ValueError, match="requires a comment"):
        CompleteWorkflowTask(task=task, actor=user).execute()


@pytest.mark.django_db
def test_complete_workflow_task_ignores_comment_when_disabled():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    document = _create_document(tenant, space)
    user = get_user_model().objects.create_user(username="alice")
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type="task",
        comment_policy=WorkflowStep.CommentPolicy.DISABLED,
    ).execute()
    instance = StartWorkflowForDocument(template=template, document=document).execute()
    task = instance.tasks.get()

    CompleteWorkflowTask(
        task=task,
        actor=user,
        comment="Soll nicht gespeichert werden.",
    ).execute()

    task.refresh_from_db()
    assert task.status == WorkflowTask.Status.COMPLETED
    assert task.completion_comment == ""


@pytest.mark.django_db
def test_start_matching_workflows_for_document_uses_trigger_document_box():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    matching_box = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    other_box = CreateDocumentSpace(
        tenant=tenant,
        name="Verträge",
        slug="vertraege",
    ).execute()
    matching_document = _create_document(tenant, matching_box)
    other_document = _create_document(tenant, other_box)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
        trigger_type=WorkflowTemplate.TriggerType.DOCUMENT_CREATED,
        document_spaces=[matching_box],
    ).execute()
    CreateWorkflowStep(template=template, name="Prüfen", step_type="task").execute()

    instances = StartMatchingWorkflowsForDocument(
        document=matching_document,
    ).execute()
    other_instances = StartMatchingWorkflowsForDocument(
        document=other_document,
    ).execute()

    assert len(instances) == 1
    assert instances[0].template == template
    assert other_instances == []


@pytest.mark.django_db
def test_start_matching_workflows_for_document_uses_explicit_child_box():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    parent_box = CreateDocumentSpace(
        tenant=tenant,
        name="Rechnungen",
        slug="rechnungen",
    ).execute()
    child_box = CreateDocumentSpace(
        tenant=tenant,
        parent=parent_box,
        name="Eingang",
        slug="eingang",
    ).execute()
    document = _create_document(tenant, child_box)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
        trigger_type=WorkflowTemplate.TriggerType.DOCUMENT_CREATED,
        document_spaces=[parent_box, child_box],
    ).execute()
    CreateWorkflowStep(template=template, name="Prüfen", step_type="task").execute()

    instances = StartMatchingWorkflowsForDocument(document=document).execute()
    duplicate_instances = StartMatchingWorkflowsForDocument(document=document).execute()

    assert len(instances) == 1
    assert duplicate_instances == []
    assert (
        WorkflowInstance.objects.filter(document=document, template=template).count()
        == 1
    )


@pytest.mark.django_db
def test_manual_workflow_is_only_available_in_configured_document_boxes():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    allowed_box = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    other_box = CreateDocumentSpace(tenant=tenant, name="Verträge").execute()
    allowed_document = _create_document(tenant, allowed_box)
    other_document = _create_document(tenant, other_box)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
        document_spaces=[allowed_box],
    ).execute()

    allowed_form = StartWorkflowForm(tenant=tenant, document=allowed_document)
    other_form = StartWorkflowForm(tenant=tenant, document=other_document)

    assert list(allowed_form.fields["template"].queryset) == [template]
    assert not other_form.fields["template"].queryset.exists()
    with pytest.raises(ValueError, match="does not apply"):
        StartWorkflowForDocument(
            template=template,
            document=other_document,
        ).execute()


@pytest.mark.django_db
def test_document_creation_starts_matching_workflows_after_commit(
    django_capture_on_commit_callbacks,
):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    box = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
        trigger_type=WorkflowTemplate.TriggerType.DOCUMENT_CREATED,
        document_spaces=[box],
    ).execute()
    CreateWorkflowStep(template=template, name="Prüfen", step_type="task").execute()

    with django_capture_on_commit_callbacks(execute=True):
        document = _create_document(tenant, box)

    assert WorkflowInstance.objects.filter(
        document=document,
        template=template,
        status=WorkflowInstance.Status.RUNNING,
    ).exists()


@pytest.mark.django_db
def test_workflow_settings_create_template_and_step(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)

    response = client.post(
        reverse(
            "workflows:settings_template_create",
            kwargs={"tenant_slug": tenant.slug},
        ),
        {
            "name": "Rechnungsprüfung",
            "slug": "rechnungspruefung",
            "description": "",
            "trigger_type": WorkflowTemplate.TriggerType.MANUAL,
            "document_spaces": [],
            "supervisor_roles": [roles["viewer"].id],
            "is_active": "on",
        },
    )
    template = WorkflowTemplate.objects.get(tenant=tenant)
    assert response.status_code == 302
    assert list(template.supervisor_roles.all()) == [roles["viewer"]]

    response = client.get(
        reverse(
            "workflows:settings_step_create",
            kwargs={"tenant_slug": tenant.slug, "template_id": template.id},
        )
    )
    content = response.content.decode()
    assert response.status_code == 200
    assert "data-choice-picker" in content
    assert 'placeholder="Rolle suchen"' in content

    response = client.post(
        reverse(
            "workflows:settings_step_create",
            kwargs={"tenant_slug": tenant.slug, "template_id": template.id},
        ),
        {
            "name": "Sachlich prüfen",
            "step_type": "approval",
            "assigned_role": roles["member"].id,
            "instructions": "Bitte prüfen.",
            "sort_order": "10",
            "comment_policy": WorkflowStep.CommentPolicy.REQUIRED,
            "requires_completion_confirmation": "on",
            "condition": WorkflowStep.Condition.WITHOUT_EINVOICE,
            "relation_picker_default_workflow_status": (
                WorkflowStep.RelationPickerWorkflowStatus.ANY
            ),
        },
    )

    step = template.steps.get()
    assert response.status_code == 302
    assert step.name == "Sachlich prüfen"
    assert step.assigned_role == roles["member"]
    assert step.comment_policy == WorkflowStep.CommentPolicy.REQUIRED
    assert step.requires_completion_confirmation is True
    assert step.condition == WorkflowStep.Condition.WITHOUT_EINVOICE

    response = client.get(
        reverse(
            "workflows:settings_template_edit",
            kwargs={"tenant_slug": tenant.slug, "template_id": template.id},
        )
    )
    content = response.content.decode()
    assert response.status_code == 200
    assert "workflow-visualization" in content
    assert "data-workflow-visualization" in content
    assert "Workflow-Ablauf" in content
    assert "Schritt 1 · Freigabe" in content
    assert "Sachlich prüfen" in content
    assert "Member" in content
    assert "Kommentar erforderlich" in content
    assert "data-workflow-step-reorder" in content
    assert f'data-flow-step-id="{step.id}"' in content
    assert f'data-step-id="{step.id}"' in content
    assert "Schritte per Ziehen sortieren." in content

    step_response = client.get(
        reverse(
            "workflows:settings_step_edit",
            kwargs={
                "tenant_slug": tenant.slug,
                "template_id": template.id,
                "step_id": step.id,
            },
        )
    )
    step_content = step_response.content.decode()
    assert step_response.status_code == 200
    assert "data-workflow-step-form" in step_content
    assert 'data-step-type-section="complete_metadata"' in step_content
    assert 'data-step-type-section="require_document_relation"' in step_content
    assert 'data-step-type-section="task approval"' in step_content
    assert 'name="requires_completion_confirmation"' in step_content
    assert '<option value="without_einvoice" selected>' in step_content
    assert "checked" in step_content
    assert "workflow-step-form.js" in step_content


@pytest.mark.django_db
def test_workflow_step_form_ignores_irrelevant_type_options(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    invoice_space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    delivery_space = CreateDocumentSpace(tenant=tenant, name="Lieferscheine").execute()
    metadata_field = DocumentMetadataField.objects.create(
        tenant=tenant,
        space=invoice_space,
        name="Kostenstelle",
        slug="kostenstelle",
        field_type=DocumentMetadataField.FieldType.TEXT,
    )
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()

    response = client.post(
        reverse(
            "workflows:settings_step_create",
            kwargs={"tenant_slug": tenant.slug, "template_id": template.id},
        ),
        {
            "name": "Normale Aufgabe",
            "step_type": WorkflowStep.StepType.TASK,
            "assigned_role": roles["member"].id,
            "required_metadata_fields": [metadata_field.id],
            "required_related_document_spaces": [delivery_space.id],
            "min_related_documents": "3",
            "related_document_requires_completed_workflow": "on",
            "relation_picker_default_document_space": delivery_space.id,
            "relation_picker_default_include_child_spaces": "",
            "relation_picker_default_workflow_status": (
                WorkflowStep.RelationPickerWorkflowStatus.COMPLETED
            ),
            "instructions": "",
            "sort_order": "10",
            "comment_policy": WorkflowStep.CommentPolicy.OPTIONAL,
        },
    )

    assert response.status_code == 302
    step = template.steps.get()
    assert step.required_metadata_fields.count() == 0
    assert step.required_related_document_spaces.count() == 0
    assert step.min_related_documents == 1
    assert step.related_document_requires_completed_workflow is False
    assert step.relation_picker_default_document_space is None
    assert step.relation_picker_default_include_child_spaces is True
    assert (
        step.relation_picker_default_workflow_status
        == WorkflowStep.RelationPickerWorkflowStatus.ANY
    )


@pytest.mark.django_db
def test_workflow_settings_saves_relation_picker_defaults(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    invoice_space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    delivery_space = CreateDocumentSpace(tenant=tenant, name="Lieferscheine").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
        document_spaces=[invoice_space],
    ).execute()

    response = client.post(
        reverse(
            "workflows:settings_step_create",
            kwargs={"tenant_slug": tenant.slug, "template_id": template.id},
        ),
        {
            "name": "Lieferschein verknüpfen",
            "step_type": WorkflowStep.StepType.REQUIRE_DOCUMENT_RELATION,
            "assigned_role": roles["member"].id,
            "required_related_document_spaces": [delivery_space.id],
            "min_related_documents": "1",
            "related_document_requires_completed_workflow": "on",
            "relation_picker_default_document_space": delivery_space.id,
            "relation_picker_default_workflow_status": (
                WorkflowStep.RelationPickerWorkflowStatus.COMPLETED
            ),
            "relation_picker_default_include_child_spaces": "on",
            "relation_picker_filters_editable": "",
            "instructions": "",
            "sort_order": "10",
            "comment_policy": WorkflowStep.CommentPolicy.DISABLED,
            "requires_completion_confirmation": "on",
        },
    )

    assert response.status_code == 302
    step = template.steps.get()
    assert step.relation_picker_default_document_space == delivery_space
    assert step.relation_picker_default_include_child_spaces is True
    assert (
        step.relation_picker_default_workflow_status
        == WorkflowStep.RelationPickerWorkflowStatus.COMPLETED
    )
    assert step.relation_picker_filters_editable is False
    assert step.requires_completion_confirmation is False


@pytest.mark.django_db
def test_workflow_settings_reorders_steps(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    first = CreateWorkflowStep(
        template=template,
        name="Erster Schritt",
        step_type=WorkflowStep.StepType.TASK,
        sort_order=10,
    ).execute()
    second = CreateWorkflowStep(
        template=template,
        name="Zweiter Schritt",
        step_type=WorkflowStep.StepType.APPROVAL,
        sort_order=20,
    ).execute()
    third = CreateWorkflowStep(
        template=template,
        name="Dritter Schritt",
        step_type=WorkflowStep.StepType.TASK,
        sort_order=30,
    ).execute()

    response = client.post(
        reverse(
            "workflows:settings_steps_reorder",
            kwargs={"tenant_slug": tenant.slug, "template_id": template.id},
        ),
        {"step_ids": [str(third.id), str(first.id), str(second.id)]},
    )

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert list(
        template.steps.order_by("sort_order").values_list("id", "sort_order")
    ) == [
        (third.id, 10),
        (first.id, 20),
        (second.id, 30),
    ]
    event = AuditEvent.objects.get(event_type="workflow_steps.reordered")
    assert event.data["previous_order"] == [first.id, second.id, third.id]
    assert event.data["next_order"] == [third.id, first.id, second.id]


@pytest.mark.django_db
def test_workflow_settings_can_delete_unused_template(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Entwurf",
        slug="entwurf",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type=WorkflowStep.StepType.TASK,
    ).execute()

    response = client.post(
        reverse(
            "workflows:settings_template_delete",
            kwargs={"tenant_slug": tenant.slug, "template_id": template.id},
        ),
        {"confirmation": "Entwurf"},
    )

    assert response.status_code == 302
    assert not WorkflowTemplate.objects.filter(id=template.id).exists()
    assert AuditEvent.objects.filter(
        event_type="workflow_template.deleted",
        object_id=str(template.id),
    ).exists()


@pytest.mark.django_db
def test_workflow_settings_cannot_delete_used_template(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Benutzt",
        slug="benutzt",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type=WorkflowStep.StepType.TASK,
    ).execute()
    StartWorkflowForDocument(template=template, document=document).execute()

    response = client.post(
        reverse(
            "workflows:settings_template_delete",
            kwargs={"tenant_slug": tenant.slug, "template_id": template.id},
        ),
        {"confirmation": "Benutzt"},
    )

    assert response.status_code == 200
    assert WorkflowTemplate.objects.filter(id=template.id).exists()
    assert "kann nicht gelöscht werden" in response.content.decode()
    assert not AuditEvent.objects.filter(
        event_type="workflow_template.deleted",
        object_id=str(template.id),
    ).exists()


@pytest.mark.django_db
def test_workflow_settings_can_delete_unused_step(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["admin"],
    )
    client.force_login(user)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    step = CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type=WorkflowStep.StepType.TASK,
    ).execute()

    response = client.post(
        reverse(
            "workflows:settings_step_delete",
            kwargs={
                "tenant_slug": tenant.slug,
                "template_id": template.id,
                "step_id": step.id,
            },
        ),
        {"confirmation": "Prüfen"},
    )

    assert response.status_code == 302
    assert not WorkflowStep.objects.filter(id=step.id).exists()
    assert AuditEvent.objects.filter(
        event_type="workflow_step.deleted",
        object_id=str(step.id),
    ).exists()


@pytest.mark.django_db
def test_update_workflow_step_role_syncs_open_running_tasks():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    step = CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    StartWorkflowForDocument(template=template, document=document).execute()
    task = WorkflowTask.objects.get(step=step)
    assert task.assigned_role == roles["member"]

    UpdateWorkflowStep(
        step=step,
        name="Prüfen",
        step_type="task",
        assigned_role=roles["admin"],
        instructions="",
        sort_order=100,
        comment_policy=WorkflowStep.CommentPolicy.OPTIONAL,
    ).execute()

    task.refresh_from_db()
    assert task.assigned_role == roles["admin"]


@pytest.mark.django_db
def test_document_detail_can_start_and_complete_workflow(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Prüfen",
        step_type="task",
        assigned_role=roles["member"],
        requires_completion_confirmation=True,
    ).execute()
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {"action": "start_workflow", "template": template.id},
    )

    task = WorkflowTask.objects.get(document=document)
    assert response.status_code == 302
    assert task.status == WorkflowTask.Status.OPEN

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )
    content = response.content.decode()
    assert "Workflow" in content
    assert "1 laufend" in content
    assert "1 Aufgabe für dich" in content
    assert "document-task-box-open" in content
    assert "document-task-complete-button" in content
    assert "Aufgabe erledigen" in content
    assert "data-workflow-completion-confirmation" in content
    assert "workflowCompletionConfirmationModal" in content
    assert "Sind Sie sicher" in content

    response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "complete_workflow_task",
            "task_id": task.id,
            "comment": "Passt.",
        },
    )

    task.refresh_from_db()
    assert response.status_code == 302
    assert task.status == WorkflowTask.Status.COMPLETED


@pytest.mark.django_db
def test_document_detail_hides_disabled_workflow_comment_and_shows_log(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
        comment_policy=WorkflowStep.CommentPolicy.DISABLED,
    ).execute()
    StartWorkflowForDocument(template=template, document=document).execute()
    task = WorkflowTask.objects.get(document=document)
    client.force_login(user)

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert "workflow-task-comment" not in content

    response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "complete_workflow_task",
            "task_id": task.id,
            "comment": "Soll nicht gespeichert werden.",
        },
    )
    assert response.status_code == 302

    task.refresh_from_db()
    assert task.completion_comment == ""

    response = client.get(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        )
    )

    content = response.content.decode()
    assert "Dokumenten-Log" in content
    assert "Workflow-Schritt erledigt" in content
    assert "Rechnungsprüfung" in content
    assert "Sachlich prüfen" in content
    assert "alice" in content


@pytest.mark.django_db
def test_assigned_viewer_role_can_complete_workflow_task_without_workflow_use(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="viewer",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["viewer"],
    )
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Prüfung",
        slug="pruefung",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Sichtung",
        step_type="task",
        assigned_role=roles["viewer"],
    ).execute()
    StartWorkflowForDocument(template=template, document=document).execute()
    task = WorkflowTask.objects.get(document=document)
    client.force_login(user)

    response = client.post(
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": document.id},
        ),
        {
            "action": "complete_workflow_task",
            "task_id": task.id,
            "comment": "Gesehen.",
        },
    )

    task.refresh_from_db()
    assert response.status_code == 302
    assert task.status == WorkflowTask.Status.COMPLETED


@pytest.mark.django_db
def test_dashboard_shows_my_open_workflow_tasks(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    visible_document = _create_document(tenant, space)
    hidden_document = _create_document(tenant, space, title="Invoice hidden")
    visible_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Freigabe",
        slug="freigabe",
    ).execute()
    hidden_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Admin-Prüfung",
        slug="admin-pruefung",
    ).execute()
    CreateWorkflowStep(
        template=visible_template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    CreateWorkflowStep(
        template=hidden_template,
        name="Administrativ prüfen",
        step_type="task",
        assigned_role=roles["admin"],
    ).execute()
    StartWorkflowForDocument(
        template=visible_template,
        document=visible_document,
    ).execute()
    StartWorkflowForDocument(
        template=hidden_template,
        document=hidden_document,
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse("documents:dashboard", kwargs={"tenant_slug": tenant.slug})
    )

    tasks = list(response.context["workflow_tasks"])
    content = response.content.decode()
    assert response.status_code == 200
    assert [task.title for task in tasks] == ["Sachlich prüfen"]
    assert response.context["workflow_tasks_count"] == 1
    assert response.context["workflow_documents_count"] == 1
    assert response.context["sidebar_open_workflow_tasks_count"] == 1
    assert response.context["unread_notifications_count"] == 1
    assert "Meine Aufgaben" in content
    assert "workflow-task-row" in content
    assert "workflow-task-step" in content
    assert "workflow-task-filter" in content
    assert "Alle Workflows" in content
    assert "app-sidebar-count-badge" in content
    assert "app-account-notification-badge" in content
    assert "Benachrichtigungen" in content
    assert "1 offene Aufgaben" in content
    assert "1 Dokument zu bearbeiten" in content
    assert "Workflow offen 0/1" in content
    assert "Sachlich prüfen" in content
    assert "Administrativ prüfen" not in content


@pytest.mark.django_db
def test_dashboard_filters_my_open_workflow_tasks_by_workflow(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    approval_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Freigabe",
        slug="freigabe",
    ).execute()
    review_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Nachprüfung",
        slug="nachpruefung",
    ).execute()
    CreateWorkflowStep(
        template=approval_template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    CreateWorkflowStep(
        template=review_template,
        name="Nachprüfung erledigen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    StartWorkflowForDocument(
        template=approval_template,
        document=_create_document(tenant, space, title="Rechnung Freigabe"),
    ).execute()
    StartWorkflowForDocument(
        template=review_template,
        document=_create_document(tenant, space, title="Rechnung Nachprüfung"),
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse("documents:dashboard", kwargs={"tenant_slug": tenant.slug}),
        {"workflow": review_template.id},
    )

    tasks = list(response.context["workflow_tasks"])
    content = response.content.decode()
    assert response.status_code == 200
    assert response.context["selected_workflow_id"] == review_template.id
    assert [task.title for task in tasks] == ["Nachprüfung erledigen"]
    assert "workflow-task-filter" in content
    assert "Freigabe" in content
    assert "Nachprüfung" in content
    assert "Sachlich prüfen" not in content
    assert "Nachprüfung erledigen" in content


@pytest.mark.django_db
def test_workflow_supervisor_can_complete_every_task_without_receiving_it_as_own():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    supervisor_role = TenantRole.objects.create(
        tenant=tenant,
        name="Workflow-Aufsicht",
        slug="workflow-aufsicht",
        can_access_all_document_spaces=False,
    )
    supervisor = get_user_model().objects.create_user(username="supervisor")
    membership = TenantMembership.objects.create(
        tenant=tenant,
        user=supervisor,
        role=supervisor_role,
    )
    membership.roles.add(supervisor_role)
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnungspruefung",
        supervisor_roles=[supervisor_role],
    ).execute()
    step = CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    document = _create_document(tenant, space)
    instance = WorkflowInstance.objects.create(
        tenant=tenant,
        template=template,
        document=document,
        current_step=step,
    )
    task = WorkflowTask.objects.create(
        tenant=tenant,
        instance=instance,
        step=step,
        document=document,
        title=step.name,
        assigned_role=roles["member"],
    )

    assert can_complete_workflow_task(supervisor, task) is True
    assert filter_documents_for_user(
        Document.objects.filter(id=document.id),
        supervisor,
        tenant,
    ).exists()
    assert not filter_workflow_tasks_for_user(
        WorkflowTask.objects.filter(id=task.id),
        supervisor,
        tenant,
    ).exists()


@pytest.mark.django_db
def test_supervisor_task_overview_shows_backlog_and_supervised_tasks(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    supervisor_role = TenantRole.objects.create(
        tenant=tenant,
        name="Workflow-Aufsicht",
        slug="workflow-aufsicht-overview",
        can_access_all_document_spaces=False,
    )
    supervisor = get_user_model().objects.create_user(username="supervisor")
    UserProfile.objects.create(
        user=supervisor,
        display_name="Sabine Aufsicht",
    )
    membership = TenantMembership.objects.create(
        tenant=tenant,
        user=supervisor,
        role=supervisor_role,
    )
    membership.roles.add(supervisor_role)
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    supervised_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="rechnungspruefung-supervisor-overview",
        supervisor_roles=[supervisor_role],
    ).execute()
    hidden_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Verdeckte Prüfung",
        slug="verdeckte-pruefung-supervisor-overview",
    ).execute()
    CreateWorkflowStep(
        template=supervised_template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    CreateWorkflowStep(
        template=hidden_template,
        name="Verdeckt prüfen",
        step_type="task",
        assigned_role=roles["admin"],
    ).execute()
    for index in range(3):
        StartWorkflowForDocument(
            template=supervised_template,
            document=_create_document(
                tenant,
                space,
                title=f"Supervisor-Rechnung {index}",
            ),
        ).execute()
    StartWorkflowForDocument(
        template=hidden_template,
        document=_create_document(tenant, space, title="Verdeckte Rechnung"),
    ).execute()
    completed_task = WorkflowTask.objects.filter(
        instance__template=supervised_template,
    ).first()
    CompleteWorkflowTask(task=completed_task, actor=supervisor).execute()
    client.force_login(supervisor)

    personal_response = client.get(
        reverse("documents:tasks", kwargs={"tenant_slug": tenant.slug})
    )
    overview_response = client.get(
        reverse("documents:supervisor_tasks", kwargs={"tenant_slug": tenant.slug})
    )

    personal_content = personal_response.content.decode()
    content = overview_response.content.decode()
    assert personal_response.status_code == 200
    assert "Supervisor-Übersicht" in personal_content
    assert personal_response.context["workflow_tasks_count"] == 0
    assert overview_response.status_code == 200
    assert overview_response.context["summary"]["open_tasks"] == 2
    assert overview_response.context["summary"]["open_documents"] == 2
    assert overview_response.context["summary"]["active_instances"] == 2
    assert overview_response.context["summary"]["completed_last_7_days"] == 1
    assert overview_response.context["completion_rows"] == [
        {
            "completed_by_id": supervisor.id,
            "completed_by__username": "supervisor",
            "completed_by__email": "",
            "completed_by__doksio_profile__display_name": "Sabine Aufsicht",
            "completed_steps": 1,
            "display_name": "Sabine Aufsicht",
            "bar_width": 100,
        }
    ]
    assert len(overview_response.context["backlog_rows"]) == 1
    assert "Rechnungsprüfung" in content
    assert "Sachlich prüfen" in content
    assert "Verdeckte Prüfung" not in content
    assert "Verdeckt prüfen" not in content
    assert "Backlog nach Workflow" in content
    assert "Erledigte Schritte nach Benutzer" in content
    assert "Sabine Aufsicht" in content
    assert "1 gesamt" in content
    assert "2 Aufgaben" in content
    assert "Supervisor" in content
    assert 'id="contextualHelpLabel">Aufgaben und Workflows</h2>' in content


@pytest.mark.django_db
def test_non_supervisor_cannot_open_supervisor_task_overview(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    user = get_user_model().objects.create_user(username="alice")
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    client.force_login(user)

    response = client.get(
        reverse("documents:supervisor_tasks", kwargs={"tenant_slug": tenant.slug})
    )

    assert response.status_code == 403


@pytest.mark.django_db
def test_workflow_task_creation_creates_in_app_notification_for_visible_member():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    member = get_user_model().objects.create_user(username="alice")
    admin = get_user_model().objects.create_user(username="admin")
    TenantMembership.objects.create(
        tenant=tenant,
        user=member,
        role=roles["member"],
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=admin,
        role=roles["admin"],
    )
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Freigabe",
        slug="freigabe-notification",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()

    StartWorkflowForDocument(template=template, document=document).execute()

    notification = Notification.objects.get(
        recipient=member,
        notification_type=Notification.Type.WORKFLOW_TASK_CREATED,
    )
    assert notification.tenant == tenant
    assert notification.document == document
    assert notification.workflow_task.title == "Sachlich prüfen"
    assert notification.notification_type == Notification.Type.WORKFLOW_TASK_CREATED
    assert notification.title == "Neue Workflow-Aufgabe"
    assert "Sachlich prüfen" in notification.body
    assert str(document.id) in notification.link_url
    assert not Notification.objects.filter(
        recipient=admin,
        notification_type=Notification.Type.WORKFLOW_TASK_CREATED,
    ).exists()


@pytest.mark.django_db
def test_workflow_start_creates_notification_for_workflow_user():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    admin = get_user_model().objects.create_user(username="admin")
    TenantMembership.objects.create(
        tenant=tenant,
        user=admin,
        role=roles["admin"],
    )
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Freigabe",
        slug="freigabe-start-notification",
    ).execute()

    StartWorkflowForDocument(template=template, document=document).execute()

    notification = Notification.objects.get(
        recipient=admin,
        notification_type=Notification.Type.WORKFLOW_STARTED,
    )
    assert notification.title == "Workflow gestartet"
    assert "Freigabe" in notification.body
    assert notification.document == document


@pytest.mark.django_db
def test_workflow_task_notification_respects_disabled_user_notifications():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    member = get_user_model().objects.create_user(username="alice")
    UserProfile.objects.create(user=member, notifications_enabled=False)
    TenantMembership.objects.create(
        tenant=tenant,
        user=member,
        role=roles["member"],
    )
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Freigabe",
        slug="freigabe-notification-disabled",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()

    StartWorkflowForDocument(template=template, document=document).execute()

    assert not Notification.objects.filter(recipient=member).exists()


@pytest.mark.django_db
def test_workflow_task_notification_respects_disabled_workflow_notifications():
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    member = get_user_model().objects.create_user(username="alice")
    UserProfile.objects.create(
        user=member,
        notifications_enabled=True,
        workflow_notifications_enabled=False,
        mention_notifications_enabled=True,
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=member,
        role=roles["member"],
    )
    document = _create_document(tenant, space)
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Freigabe",
        slug="freigabe-workflow-notification-disabled",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()

    StartWorkflowForDocument(template=template, document=document).execute()

    assert not Notification.objects.filter(recipient=member).exists()


@pytest.mark.django_db
def test_task_list_shows_my_open_workflow_tasks_paginated(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    visible_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Freigabe",
        slug="freigabe",
    ).execute()
    hidden_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Admin-Prüfung",
        slug="admin-pruefung",
    ).execute()
    CreateWorkflowStep(
        template=visible_template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    CreateWorkflowStep(
        template=hidden_template,
        name="Administrativ prüfen",
        step_type="task",
        assigned_role=roles["admin"],
    ).execute()
    documents = []
    for index in range(30):
        document = _create_document(tenant, space, title=f"Rechnung {index}")
        documents.append(document)
        StartWorkflowForDocument(
            template=visible_template,
            document=document,
        ).execute()
    StartWorkflowForDocument(
        template=hidden_template,
        document=_create_document(tenant, space, title="Admin-Rechnung"),
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse("documents:tasks", kwargs={"tenant_slug": tenant.slug}),
        {"page": "2"},
    )

    tasks = list(response.context["workflow_tasks"])
    content = response.content.decode()
    assert response.status_code == 200
    assert len(tasks) == 5
    assert response.context["workflow_tasks_count"] == 30
    assert response.context["workflow_documents_count"] == 30
    assert "Meine Aufgaben" in content
    assert "30 offene Aufgaben" in content
    assert "workflow-task-row" in content
    assert "workflow-task-step" in content
    assert "Sachlich prüfen" in content
    assert "Administrativ prüfen" not in content
    assert "page=1" in content
    assert "nav_position=26" in content

    detail_response = client.get(
        reverse(
            "documents:detail",
            kwargs={
                "tenant_slug": tenant.slug,
                "document_id": documents[25].id,
            },
        ),
        {
            "back": response.wsgi_request.get_full_path(),
            "nav": str(response.context["workflow_task_document_nav"]),
            "nav_position": "26",
        },
    )
    detail_content = detail_response.content.decode()
    assert detail_response.status_code == 200
    assert "Dokument 26 von 30" in detail_content
    assert (
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": documents[24].id},
        )
        in detail_content
    )
    assert (
        reverse(
            "documents:detail",
            kwargs={"tenant_slug": tenant.slug, "document_id": documents[26].id},
        )
        in detail_content
    )


@pytest.mark.django_db
def test_task_list_filters_my_open_workflow_tasks_by_workflow(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    approval_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Freigabe",
        slug="freigabe",
    ).execute()
    review_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Nachprüfung",
        slug="nachpruefung",
    ).execute()
    hidden_template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Admin-Prüfung",
        slug="admin-pruefung-filter",
    ).execute()
    CreateWorkflowStep(
        template=approval_template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    CreateWorkflowStep(
        template=review_template,
        name="Nachprüfung erledigen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    CreateWorkflowStep(
        template=hidden_template,
        name="Administrativ prüfen",
        step_type="task",
        assigned_role=roles["admin"],
    ).execute()
    StartWorkflowForDocument(
        template=approval_template,
        document=_create_document(tenant, space, title="Rechnung Freigabe"),
    ).execute()
    StartWorkflowForDocument(
        template=review_template,
        document=_create_document(tenant, space, title="Rechnung Nachprüfung"),
    ).execute()
    StartWorkflowForDocument(
        template=hidden_template,
        document=_create_document(tenant, space, title="Rechnung Admin"),
    ).execute()
    client.force_login(user)

    response = client.get(
        reverse("documents:tasks", kwargs={"tenant_slug": tenant.slug}),
        {"workflow": review_template.id},
    )

    tasks = list(response.context["workflow_tasks"])
    content = response.content.decode()
    assert response.status_code == 200
    assert response.context["selected_workflow_id"] == review_template.id
    assert response.context["workflow_tasks_count"] == 1
    assert [task.title for task in tasks] == ["Nachprüfung erledigen"]
    assert "workflow-task-filter" in content
    assert "Freigabe" in content
    assert "Nachprüfung" in content
    assert "Admin-Prüfung" not in content
    assert "Sachlich prüfen" not in content
    assert "Nachprüfung erledigen" in content


@pytest.mark.django_db
def test_task_navigation_survives_completing_current_task(client):
    tenant = Tenant.objects.create(name="Acme GmbH", slug="acme")
    roles = EnsureDefaultTenantRoles(tenant=tenant).execute()
    space = CreateDocumentSpace(tenant=tenant, name="Rechnungen").execute()
    user = get_user_model().objects.create_user(
        username="alice",
        password="secret",
    )
    TenantMembership.objects.create(
        tenant=tenant,
        user=user,
        role=roles["member"],
    )
    template = CreateWorkflowTemplate(
        tenant=tenant,
        name="Rechnungsprüfung",
        slug="navigation-nach-aufgabe",
    ).execute()
    CreateWorkflowStep(
        template=template,
        name="Sachlich prüfen",
        step_type="task",
        assigned_role=roles["member"],
    ).execute()
    documents = []
    tasks = []
    for index in range(3):
        document = _create_document(
            tenant,
            space,
            title=f"Navigation {index + 1}",
        )
        documents.append(document)
        instance = StartWorkflowForDocument(
            template=template,
            document=document,
        ).execute()
        tasks.append(instance.tasks.get(status=WorkflowTask.Status.OPEN))
    client.force_login(user)

    task_list_response = client.get(
        reverse("documents:tasks", kwargs={"tenant_slug": tenant.slug})
    )
    task_list_url = task_list_response.wsgi_request.get_full_path()
    navigation_token = str(
        task_list_response.context["workflow_task_document_nav"]
    )
    detail_path = reverse(
        "documents:detail",
        kwargs={"tenant_slug": tenant.slug, "document_id": documents[1].id},
    )
    detail_url = f"{detail_path}?{urlencode({
        'back': task_list_url,
        'nav': navigation_token,
        'nav_position': 2,
    })}"

    response = client.post(
        detail_url,
        {
            "action": "complete_workflow_task",
            "task_id": tasks[1].id,
            "comment": "",
        },
        follow=True,
    )

    content = response.content.decode()
    assert response.status_code == 200
    assert response.context["document_nav_detached"] is True
    assert response.context["document_nav_total"] == 2
    assert "Bearbeitet · 2 Dokumente verbleibend" in content
    assert f"/documents/{documents[0].id}/" in response.context[
        "previous_document_url"
    ]
    assert "nav_position=1" in response.context["previous_document_url"]
    assert f"/documents/{documents[2].id}/" in response.context["next_document_url"]
    assert "nav_position=2" in response.context["next_document_url"]

    next_response = client.get(response.context["next_document_url"])

    assert next_response.status_code == 200
    assert next_response.context["document"] == documents[2]
    assert next_response.context["document_nav_current"] == 2
    assert next_response.context["document_nav_total"] == 2
