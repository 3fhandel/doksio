from __future__ import annotations

from django import forms
from django.utils.text import slugify

from doksio.accounts.models import TenantRole
from doksio.documents.models import DocumentMetadataField, DocumentSpace
from doksio.tenancy.models import Tenant
from doksio.workflows.models import WorkflowStep, WorkflowTemplate


class WorkflowTemplateForm(forms.Form):
    name = forms.CharField(
        label="Name",
        max_length=160,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    slug = forms.SlugField(
        label="Slug",
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    description = forms.CharField(
        label="Beschreibung",
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )
    trigger_type = forms.ChoiceField(
        label="Start",
        choices=WorkflowTemplate.TriggerType.choices,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    document_spaces = forms.ModelMultipleChoiceField(
        label="Dokumentenboxen",
        required=False,
        queryset=DocumentSpace.objects.none(),
        widget=forms.CheckboxSelectMultiple(
            attrs={"class": "form-check-input"},
        ),
        help_text=(
            "Der Workflow kann nur für Dokumente in diesen Boxen gestartet werden. "
            "Ohne Auswahl gilt er für alle Dokumentenboxen."
        ),
    )
    supervisor_roles = forms.ModelMultipleChoiceField(
        label="Supervisor-Gruppen",
        required=False,
        queryset=TenantRole.objects.none(),
        widget=forms.CheckboxSelectMultiple(
            attrs={"class": "form-check-input"},
        ),
        help_text=(
            "Mitglieder dieser Rollen dürfen alle Aufgaben des Workflows "
            "bearbeiten und seine Detailauswertung ansehen. Die Aufgaben werden "
            "dadurch nicht zu persönlichen Aufgaben."
        ),
    )
    is_active = forms.BooleanField(
        label="Aktiv",
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def __init__(
        self,
        *args,
        tenant: Tenant,
        template: WorkflowTemplate | None = None,
        **kwargs,
    ) -> None:
        self.tenant = tenant
        self.template = template
        super().__init__(*args, **kwargs)
        self.fields["document_spaces"].queryset = DocumentSpace.objects.filter(
            tenant=tenant,
            is_active=True,
            deleted_at__isnull=True,
        ).order_by("path")
        self.fields["supervisor_roles"].queryset = TenantRole.objects.filter(
            tenant=tenant,
            is_active=True,
        ).order_by("name")

    def clean_slug(self) -> str:
        name = self.cleaned_data.get("name", "")
        slug = self.cleaned_data["slug"] or slugify(name)
        if not slug:
            raise forms.ValidationError("Der Slug darf nicht leer sein.")

        duplicates = WorkflowTemplate.objects.filter(
            tenant=self.tenant,
            slug=slug,
        )
        if self.template is not None:
            duplicates = duplicates.exclude(id=self.template.id)
        if duplicates.exists():
            raise forms.ValidationError("Dieser Workflow-Slug existiert bereits.")
        return slug


class WorkflowStepForm(forms.Form):
    condition = forms.ChoiceField(
        label="Schritt ausführen",
        choices=WorkflowStep.Condition.choices,
        initial=WorkflowStep.Condition.ALWAYS,
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, tenant: Tenant, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["assigned_role"].queryset = TenantRole.objects.filter(
            tenant=tenant,
            is_active=True,
        ).order_by("name")
        self.fields["required_metadata_fields"].queryset = (
            DocumentMetadataField.objects.select_related("space")
            .filter(
                tenant=tenant,
                is_active=True,
                space__deleted_at__isnull=True,
            )
            .order_by("space__path", "sort_order", "name")
        )
        self.fields["required_related_document_spaces"].queryset = (
            DocumentSpace.objects.filter(
                tenant=tenant,
                is_active=True,
                deleted_at__isnull=True,
            ).order_by("path")
        )
        self.fields["relation_picker_default_document_space"].queryset = (
            DocumentSpace.objects.filter(
                tenant=tenant,
                is_active=True,
                deleted_at__isnull=True,
            ).order_by("path")
        )

    name = forms.CharField(
        label="Name",
        max_length=160,
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    step_type = forms.ChoiceField(
        label="Typ",
        choices=WorkflowStep.StepType.choices,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    assigned_role = forms.ModelChoiceField(
        label="Zuständige Rolle",
        required=False,
        queryset=TenantRole.objects.none(),
        empty_label="Keine feste Rolle",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    required_metadata_fields = forms.ModelMultipleChoiceField(
        label="Pflicht-Metadaten",
        required=False,
        queryset=DocumentMetadataField.objects.none(),
        widget=forms.CheckboxSelectMultiple(
            attrs={"class": "workflow-metadata-checks"},
        ),
        help_text=(
            "Nur für den Schritt „Daten vervollständigen“. Wenn alle Felder "
            "bereits gefüllt sind, läuft der Schritt automatisch durch."
        ),
    )
    min_related_documents = forms.IntegerField(
        label="Mindestanzahl verknüpfter Dokumente",
        min_value=1,
        initial=1,
        required=False,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
        help_text="Nur für den Schritt „Dokumentverknüpfung erforderlich“.",
    )
    required_related_document_spaces = forms.ModelMultipleChoiceField(
        label="Erlaubte Dokumentenboxen für verknüpfte Dokumente",
        required=False,
        queryset=DocumentSpace.objects.none(),
        widget=forms.CheckboxSelectMultiple(
            attrs={"class": "workflow-metadata-checks"},
        ),
        help_text="Leer lassen, wenn jede sichtbare Dokumentenbox zulässig ist.",
    )
    related_document_requires_completed_workflow = forms.BooleanField(
        label="Verknüpftes Dokument muss einen abgeschlossenen Workflow haben",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    relation_picker_default_document_space = forms.ModelChoiceField(
        label="Vorausgewählte Dokumentenbox im Verknüpfungsdialog",
        required=False,
        queryset=DocumentSpace.objects.none(),
        empty_label="Keine Vorauswahl",
        widget=forms.Select(attrs={"class": "form-select"}),
        help_text="Nur als Suchfilter-Vorbelegung, keine fachliche Pflicht.",
    )
    relation_picker_default_include_child_spaces = forms.BooleanField(
        label="Unterboxen im Verknüpfungsdialog vorauswählen",
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    relation_picker_default_workflow_status = forms.ChoiceField(
        label="Vorausgewählter Workflowstatus im Verknüpfungsdialog",
        choices=WorkflowStep.RelationPickerWorkflowStatus.choices,
        initial=WorkflowStep.RelationPickerWorkflowStatus.ANY,
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    relation_picker_filters_editable = forms.BooleanField(
        label="Suchfilter im Verknüpfungsdialog dürfen geändert werden",
        required=False,
        initial=True,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    instructions = forms.CharField(
        label="Anweisung",
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}),
    )
    sort_order = forms.IntegerField(
        label="Reihenfolge",
        min_value=0,
        initial=100,
        widget=forms.NumberInput(attrs={"class": "form-control"}),
    )
    comment_policy = forms.ChoiceField(
        label="Kommentar",
        choices=WorkflowStep.CommentPolicy.choices,
        initial=WorkflowStep.CommentPolicy.OPTIONAL,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    requires_completion_confirmation = forms.BooleanField(
        label="Erledigen muss zusätzlich bestätigt werden",
        required=False,
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def clean_relation_picker_default_workflow_status(self) -> str:
        return (
            self.cleaned_data.get("relation_picker_default_workflow_status")
            or WorkflowStep.RelationPickerWorkflowStatus.ANY
        )

    def clean(self):
        cleaned_data = super().clean()
        step_type = cleaned_data.get("step_type")
        if step_type not in {
            WorkflowStep.StepType.TASK,
            WorkflowStep.StepType.APPROVAL,
        }:
            cleaned_data["requires_completion_confirmation"] = False
        if step_type != WorkflowStep.StepType.COMPLETE_METADATA:
            cleaned_data["required_metadata_fields"] = (
                self.fields["required_metadata_fields"].queryset.none()
            )
        if step_type != WorkflowStep.StepType.REQUIRE_DOCUMENT_RELATION:
            cleaned_data["required_related_document_spaces"] = (
                self.fields["required_related_document_spaces"].queryset.none()
            )
            cleaned_data["min_related_documents"] = 1
            cleaned_data["related_document_requires_completed_workflow"] = False
            cleaned_data["relation_picker_default_document_space"] = None
            cleaned_data["relation_picker_default_include_child_spaces"] = True
            cleaned_data["relation_picker_default_workflow_status"] = (
                WorkflowStep.RelationPickerWorkflowStatus.ANY
            )
            cleaned_data["relation_picker_filters_editable"] = True
        return cleaned_data


class StartWorkflowForm(forms.Form):
    def __init__(self, *args, tenant: Tenant, document=None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        templates = WorkflowTemplate.objects.filter(
            tenant=tenant,
            is_active=True,
            trigger_type=WorkflowTemplate.TriggerType.MANUAL,
        ).prefetch_related("document_spaces")
        if document is not None:
            from doksio.workflows.services import workflow_template_applies_to_document

            template_ids = [
                template.id
                for template in templates
                if workflow_template_applies_to_document(template, document)
            ]
            templates = templates.filter(id__in=template_ids)
        self.fields["template"].queryset = templates.order_by("name")

    template = forms.ModelChoiceField(
        label="Workflow",
        queryset=WorkflowTemplate.objects.none(),
        empty_label="Bitte wählen",
        widget=forms.Select(attrs={"class": "form-select"}),
    )


class CompleteWorkflowTaskForm(forms.Form):
    task_id = forms.IntegerField(widget=forms.HiddenInput)
    comment = forms.CharField(
        label="Kommentar",
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}),
    )
