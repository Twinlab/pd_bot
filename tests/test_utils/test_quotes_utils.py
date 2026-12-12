"""Тесты для модуля quotes_utils.py."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from utils import quotes_utils
from utils.quotes_utils import (
    FolderNotFoundError,
    NoImagesFoundError,
    get_images_from_folder,
    get_quotes_path,
    get_random_image_from_folder,
    get_supported_extensions,
    scan_quotes_folders,
    send_random_quote_image,
    validate_folder_exists,
)


@pytest.fixture(autouse=True)
def _clear_quotes_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолирует кэш старых коллекций между тестами."""
    monkeypatch.setattr(quotes_utils, "_folder_listing_cache", {})
    monkeypatch.setattr(quotes_utils, "_folders_list_cache", None)


@pytest.fixture
def archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Подменяет настройки старой коллекции во временной папке."""
    monkeypatch.setattr(quotes_utils, "get_quotes_path", lambda: tmp_path)
    monkeypatch.setattr(quotes_utils, "get_supported_extensions", lambda: [".jpg", ".png"])
    return tmp_path


class TestQuotesUtilsBasic:
    """Тесты для базовых функций quotes_utils."""

    @patch("utils.quotes_utils.get_settings")
    def test_get_quotes_path(self, mock_get_settings):
        """Тест получения пути к папке quotes."""
        mock_settings = MagicMock()
        mock_settings.fun.quotes.assets_path = "test/quotes"
        mock_get_settings.return_value = mock_settings

        result = get_quotes_path()

        assert isinstance(result, Path)
        assert result == Path("test/quotes")

    @patch("utils.quotes_utils.get_settings")
    def test_get_supported_extensions(self, mock_get_settings):
        """Тест получения поддерживаемых расширений."""
        mock_settings = MagicMock()
        mock_settings.fun.quotes.supported_extensions = [".jpg", ".png", ".gif"]
        mock_get_settings.return_value = mock_settings

        result = get_supported_extensions()

        assert result == [".jpg", ".png", ".gif"]


def test_scan_quotes_folders_success(archive: Path) -> None:
    """В выборку входят только папки с файлами разрешённых типов."""
    for folder, filename in (("second", "photo.jpg"), ("first", "quote.PNG"), ("empty", "a.txt")):
        (archive / folder).mkdir()
        (archive / folder / filename).touch()
    (archive / "empty" / "fake.jpg").mkdir()
    (archive / "image.jpg").touch()

    assert scan_quotes_folders() == ["first", "second"]


@patch("utils.quotes_utils.get_quotes_path")
def test_scan_quotes_folders_no_directory(mock_path: MagicMock, tmp_path: Path) -> None:
    mock_path.return_value = tmp_path / "missing"
    assert scan_quotes_folders() == []


@patch("utils.quotes_utils.get_quotes_path")
def test_scan_quotes_folders_error(mock_path: MagicMock) -> None:
    mock_path.return_value.exists.return_value = True
    mock_path.return_value.iterdir.side_effect = PermissionError("Access denied")
    assert scan_quotes_folders() == []


def test_validate_folder_exists(archive: Path) -> None:
    (archive / "quotes").mkdir()
    assert not validate_folder_exists("quotes")
    (archive / "quotes" / "photo.JPG").touch()
    assert validate_folder_exists("quotes")


@pytest.mark.parametrize("name", ["", None, "nonexistent", ".."])
def test_validate_folder_rejects_missing_or_invalid_names(archive: Path, name: str) -> None:
    assert not validate_folder_exists(name)


def test_get_images_from_folder_not_found(archive: Path) -> None:
    with pytest.raises(FolderNotFoundError):
        get_images_from_folder("missing")


def test_get_images_from_folder_success(archive: Path) -> None:
    folder = archive / "quotes"
    folder.mkdir()
    for filename in ("one.jpg", "two.PNG", "text.txt"):
        (folder / filename).touch()
    (folder / "subfolder.jpg").mkdir()

    images = get_images_from_folder("quotes")
    assert sorted(images) == [folder / "one.jpg", folder / "two.PNG"]


def test_scan_and_image_cache_return_copies_until_expiry(archive: Path) -> None:
    folder = archive / "one"
    folder.mkdir()
    first = folder / "1.png"
    first.touch()
    with patch("utils.quotes_utils.time") as fake_time:
        clock = fake_time.monotonic
        clock.return_value = 100
        scan_quotes_folders().clear()
        get_images_from_folder("one").clear()
        second = folder / "2.jpg"
        second.touch()
        (archive / "two").mkdir()
        (archive / "two" / "pic.png").touch()

        clock.return_value += quotes_utils._FOLDER_CACHE_TTL - 1
        assert scan_quotes_folders() == ["one"]
        assert get_images_from_folder("one") == [first]
        clock.return_value += 1
        assert scan_quotes_folders() == ["one", "two"]
        assert sorted(get_images_from_folder("one")) == [first, second]


class TestGetRandomImageFromFolder:
    """Тесты для функции get_random_image_from_folder."""

    @patch("utils.quotes_utils.get_images_from_folder")
    def test_get_random_image_from_folder_success(self, mock_get_images):
        """Тест получения случайного изображения."""
        mock_images = [Path("image1.jpg"), Path("image2.png")]
        mock_get_images.return_value = mock_images

        result = get_random_image_from_folder("test_folder")

        assert result in mock_images
        mock_get_images.assert_called_once_with("test_folder")

    @patch("utils.quotes_utils.get_images_from_folder")
    def test_get_random_image_from_folder_error(self, mock_get_images):
        """Тест обработки ошибки при получении случайного изображения."""
        mock_get_images.side_effect = FolderNotFoundError("Folder not found")

        with pytest.raises(FolderNotFoundError):
            get_random_image_from_folder("nonexistent")


@patch("utils.quotes_utils.get_random_image_from_folder")
async def test_send_random_quote_image_success(mock_get_image: MagicMock) -> None:
    """Команда выдаёт старую цитату как обычное вложение."""
    mock_get_image.return_value.name = "test_image.jpg"
    mock_get_image.return_value.read_bytes.return_value = b"fake-image-bytes"
    ctx = MagicMock(send=AsyncMock())

    await send_random_quote_image(ctx, "test_folder")

    mock_get_image.assert_called_once_with("test_folder")
    mock_get_image.return_value.read_bytes.assert_called_once()
    ctx.send.assert_awaited_once()
    sent = ctx.send.await_args.kwargs
    assert sent["ephemeral"] is False
    assert "embed" not in sent
    assert sent["file"].filename == "test_image.jpg"
    assert sent["file"].fp.read() == b"fake-image-bytes"


@pytest.mark.parametrize(
    ("error", "title", "description"),
    [
        (FolderNotFoundError("Нет папки"), "❌ Ошибка", "Нет папки"),
        (NoImagesFoundError("Нет файлов"), "❌ Ошибка", "Нет файлов"),
        (
            OSError("private details"),
            "❌ Произошла ошибка",
            "Не удалось отправить изображение. Попробуйте позже.",
        ),
    ],
)
async def test_image_error_is_private(error: Exception, title: str, description: str) -> None:
    ctx = MagicMock(send=AsyncMock())
    with (
        patch("utils.quotes_utils.get_random_image_from_folder", side_effect=error),
        patch("utils.quotes_utils.get_settings") as settings,
    ):
        settings.return_value.colors.error = "#ff0000"
        await send_random_quote_image(ctx, "test_folder")

    ctx.send.assert_awaited_once()
    sent = ctx.send.await_args.kwargs
    assert sent["ephemeral"] is True
    assert sent["embed"].title == title
    assert sent["embed"].description == description
    assert sent["embed"].colour.value == 0xFF0000
