"""Attach a directory of local images to a studio.

Every file is uploaded through :func:`apps.studios.services.add_studio_image`
so Cloudinary and PostgreSQL stay in sync. With ``--replace`` the studio's
existing images are removed only after every new upload has succeeded, which
keeps the gallery usable if a file is rejected midway.
"""

import mimetypes
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Max

from apps.studios.models import Studio
from apps.studios.services import add_studio_image, delete_studio_image

ALLOWED_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


class Command(BaseCommand):
    help = (
        "Upload local JPEG/PNG/WebP files to a studio. Use --replace to "
        "remove the studio's existing images after the uploads succeed."
    )

    def add_arguments(self, parser):
        parser.add_argument("studio", help="Studio slug.")
        parser.add_argument(
            "directory",
            help="Directory containing the images, in filename order.",
        )
        parser.add_argument(
            "--replace",
            action="store_true",
            help="Remove the studio's existing images after all uploads succeed.",
        )
        parser.add_argument(
            "--alt-prefix",
            default="",
            help="Prefix for generated alt text (default: the studio name).",
        )

    def handle(self, *args, **options):
        studio = Studio.objects.filter(slug__iexact=options["studio"]).first()
        if studio is None:
            raise CommandError(
                f"No studio with slug {options['studio']!r}."
            )

        directory = Path(options["directory"]).expanduser()
        if not directory.is_dir():
            raise CommandError(f"{directory} is not a directory.")

        files = sorted(
            path
            for path in directory.iterdir()
            if path.is_file() and path.suffix.lower() in ALLOWED_SUFFIXES
        )
        if not files:
            raise CommandError(
                f"No JPEG, PNG or WebP images found in {directory}."
            )

        existing_images = list(studio.images.all())
        highest_order = studio.images.aggregate(
            max_order=Max("display_order")
        )["max_order"]
        if options["replace"] or highest_order is None:
            start_order = 0
        else:
            start_order = highest_order + 1

        alt_prefix = options["alt_prefix"].strip() or studio.name
        created_images = []
        try:
            for offset, path in enumerate(files):
                content_type = (
                    mimetypes.guess_type(path.name)[0]
                    or "application/octet-stream"
                )
                with path.open("rb") as source:
                    upload = SimpleUploadedFile(
                        path.name,
                        source.read(),
                        content_type=content_type,
                    )
                created_images.append(
                    add_studio_image(
                        studio=studio,
                        image=upload,
                        alt_text=f"{alt_prefix} — photo {offset + 1}",
                        display_order=start_order + offset,
                    )
                )
        except Exception:
            self._remove_partial_uploads(created_images)
            raise

        removed = 0
        if options["replace"]:
            for image in existing_images:
                delete_studio_image(image=image)
                removed += 1

        message = f"Uploaded {len(created_images)} image(s) to {studio.name}."
        if options["replace"]:
            message += f" Removed {removed} previous image(s)."
        self.stdout.write(self.style.SUCCESS(message))

    def _remove_partial_uploads(self, images):
        """Best-effort cleanup so a failed run does not leave a partial set."""

        for image in images:
            try:
                delete_studio_image(image=image)
            except Exception as exc:  # provider failures must not hide the cause
                self.stderr.write(
                    f"Could not remove partial upload {image.pk}: {exc}"
                )
