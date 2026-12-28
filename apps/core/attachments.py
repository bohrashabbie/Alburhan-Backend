"""Photos and PDFs kept with any document (an invoice, a delivery note, a transfer…), for the
staff's own reference: never printed, and changing nothing on the document.

A viewset takes part by using `AttachmentsMixin`:
GET/POST <resource>/<id>/attachments/ and DELETE <resource>/<id>/attachments/<file id>/."""

from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import post_delete
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from .images import ImageUploadSerializer, check_pdf

MAX_FILES = 10


def attachment_path(instance, filename):
    """A fresh name per upload, in the document's own folder."""
    folder = instance.document_type.replace(".", "/")
    return f"attachments/{folder}/{instance.document_id}/{uuid4().hex[:10]}{Path(filename).suffix.lower()}"


class Attachment(models.Model):
    # The model it belongs to, e.g. "sales.invoice", and its id.
    document_type = models.CharField(max_length=100)
    document_id = models.PositiveBigIntegerField()
    file = models.FileField(upload_to=attachment_path)
    # A PDF's own file name, to tell them apart; empty for a picture.
    pdf_name = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = "core"
        ordering = ["id"]
        indexes = [models.Index(fields=["document_type", "document_id"])]

    def __str__(self):
        return f"File {self.pk} of {self.document_type} {self.document_id}"


def _files_leave_with_their_document(sender, instance, **kwargs):
    """Deleting a document takes its files along."""
    label = sender._meta.label_lower
    for row in Attachment.objects.filter(document_type=label, document_id=instance.pk):
        file = row.file
        row.delete()
        transaction.on_commit(lambda file=file: file.delete(save=False))


class AttachmentsMixin:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        queryset = getattr(cls, "queryset", None)
        if queryset is not None:
            post_delete.connect(
                _files_leave_with_their_document,
                sender=queryset.model,
                dispatch_uid=f"attachments-{queryset.model._meta.label_lower}",
            )

    def attachment_permission(self) -> str:
        """Seeing the document shows its files; whoever may change or make such a document may
        add and remove them (also once it is posted)."""
        if self.action == "attachments":
            return f"{self.permission_resource}.view"
        update = f"{self.permission_resource}.update"
        user = self.request.user
        if user.is_authenticated and not user.has_erp_permission(update):
            return f"{self.permission_resource}.create"
        return update

    def _attachments(self):
        document = self.get_object()
        return document, Attachment.objects.filter(
            document_type=document._meta.label_lower, document_id=document.pk
        )

    @staticmethod
    def _attachment_rows(files) -> list[dict]:
        return [{"id": row.pk, "url": row.file.url, "pdf_name": row.pdf_name} for row in files]

    @extend_schema(responses={200: {"type": "array", "items": {"type": "object"}}})
    @action(detail=True, methods=["get"])
    def attachments(self, request, pk=None):
        """The photos and PDFs kept with this document."""
        return Response(self._attachment_rows(self._attachments()[1]))

    @extend_schema(request=ImageUploadSerializer)
    @attachments.mapping.post
    def add_attachment(self, request, pk=None):
        """Keep a photo (multipart `image`) or a PDF (`file`) with this document."""
        document, files = self._attachments()
        pdf = request.FILES.get("file")
        if pdf is not None:
            file, name = check_pdf(pdf), pdf.name[-200:]
        else:
            upload = ImageUploadSerializer(data=request.data)
            upload.is_valid(raise_exception=True)
            file, name = upload.validated_data["image"], ""
        if files.count() >= MAX_FILES:
            raise ValidationError(
                {"file": f"A document can have at most {MAX_FILES} photos and PDFs."}
            )
        Attachment.objects.create(
            document_type=document._meta.label_lower,
            document_id=document.pk,
            file=file,
            pdf_name=name,
            created_by=request.user,
        )
        return Response(self._attachment_rows(files.all()), status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["delete"], url_path=r"attachments/(?P<file_id>\d+)")
    def remove_attachment(self, request, pk=None, file_id=None):
        _document, files = self._attachments()
        row = files.filter(pk=file_id).first()
        if row is None:
            raise NotFound("This file is no longer there.")
        file = row.file
        row.delete()
        file.delete(save=False)
        return Response(self._attachment_rows(files.all()))
