from django.db import models


class DocumentFormats(models.TextChoices):
    PDF = "pdf", "PDF"
    PNG = "png", "PNG"
    JPEG = "jpeg", "JPG/JPEG"
    DOC = "doc", "DOC"
    DOCX = "docx", "DOCX"
    ODT = "odt", "ODT"
