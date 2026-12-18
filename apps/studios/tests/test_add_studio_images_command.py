"""Tests for the ``add_studio_images`` management command."""

from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from PIL import Image

from apps.common.cloudinary import UploadedImage
from apps.studios.models import StudioImage
from apps.studios.tests.factories import make_studio, make_studio_image

pytestmark = pytest.mark.django_db


def _write_image(directory, name, color):
    path = directory / name
    Image.new("RGB", (32, 32), color).save(path, format="JPEG")
    return path


def _uploads(count):
    return [
        UploadedImage(
            url=f"https://res.cloudinary.com/demo/image/upload/{index}.jpg",
            public_id=f"mystudio/studios/test-{index}",
        )
        for index in range(count)
    ]


@mock.patch("apps.studios.services.delete_image")
@mock.patch("apps.studios.services.upload_image")
def test_command_uploads_images_in_filename_order(
    upload_mock, delete_mock, tmp_path
):
    studio = make_studio(name="My Studio", slug="my-studio")
    make_studio_image(studio=studio, display_order=0)
    _write_image(tmp_path, "b.jpg", (200, 100, 50))
    _write_image(tmp_path, "a.jpg", (50, 100, 200))
    upload_mock.side_effect = _uploads(2)

    call_command("add_studio_images", "my-studio", str(tmp_path))

    images = list(studio.images.order_by("display_order"))
    assert [image.display_order for image in images] == [0, 1, 2]
    assert [image.alt_text for image in images[1:]] == [
        "My Studio — photo 1",
        "My Studio — photo 2",
    ]
    assert upload_mock.call_count == 2
    assert delete_mock.call_count == 0


@mock.patch("apps.studios.services.delete_image")
@mock.patch("apps.studios.services.upload_image")
def test_replace_removes_existing_images_after_upload(
    upload_mock, delete_mock, tmp_path
):
    studio = make_studio(name="My Studio", slug="my-studio")
    old_image = make_studio_image(studio=studio, display_order=0)
    _write_image(tmp_path, "new.jpg", (10, 20, 30))
    upload_mock.return_value = _uploads(1)[0]

    call_command(
        "add_studio_images", "my-studio", str(tmp_path), replace=True
    )

    assert not StudioImage.objects.filter(pk=old_image.pk).exists()
    images = list(studio.images.all())
    assert len(images) == 1
    assert images[0].display_order == 0
    assert images[0].alt_text == "My Studio — photo 1"
    delete_mock.assert_called_once_with(old_image.cloudinary_public_id)


@mock.patch("apps.studios.services.delete_image")
@mock.patch("apps.studios.services.upload_image")
def test_partial_upload_is_cleaned_up(upload_mock, delete_mock, tmp_path):
    studio = make_studio(name="My Studio", slug="my-studio")
    _write_image(tmp_path, "a.jpg", (10, 20, 30))
    _write_image(tmp_path, "b.jpg", (30, 20, 10))
    upload_mock.side_effect = [_uploads(1)[0], RuntimeError("provider down")]

    with pytest.raises(RuntimeError, match="provider down"):
        call_command("add_studio_images", "my-studio", str(tmp_path))

    assert StudioImage.objects.filter(studio=studio).count() == 0
    delete_mock.assert_called_once()


def test_unknown_studio_raises_command_error(tmp_path):
    _write_image(tmp_path, "a.jpg", (10, 20, 30))

    with pytest.raises(CommandError, match="No studio with slug"):
        call_command("add_studio_images", "missing", str(tmp_path))


def test_empty_directory_raises_command_error(tmp_path):
    make_studio(name="My Studio", slug="my-studio")

    with pytest.raises(CommandError, match="No JPEG, PNG or WebP images"):
        call_command("add_studio_images", "my-studio", str(tmp_path))
