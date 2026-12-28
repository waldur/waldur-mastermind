from django.db import models


class ImageDiskFormats(models.TextChoices):
    QCOW2 = "qcow2"
    RAW = "raw"
    VHD = "vhd"
    VMDK = "vmdk"
    VDI = "vdi"
    ISO = "iso"
    AKI = "aki"
    AMI = "ami"
    ARI = "ari"


class ImageContainerFormats(models.TextChoices):
    BARE = "bare"
    OVF = "ovf"
    AKI = "aki"
    AMI = "ami"
    ARI = "ari"


class ImageVisibilities(models.TextChoices):
    PRIVATE = "private"
    PUBLIC = "public"
