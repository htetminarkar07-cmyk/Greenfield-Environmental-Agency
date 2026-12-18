import uuid
from pathlib import Path
from unittest.mock import Mock

import main as main
from main import GEADataProcessor


def make_app():
    """Create the application without opening the Tkinter window."""
    app = GEADataProcessor.__new__(GEADataProcessor)
    app.current_validation_log_file = None
    app.validation_log_active = False
    return app


def mock_api(monkeypatch, test_uuid):
    """Make the API return a test UUID instead of using the internet."""
    response = Mock()
    response.json.return_value = [str(test_uuid)]
    monkeypatch.setattr(
        main.requests,
        "get",
        lambda *args, **kwargs: response
    )


# Check that a UUID from the API is returned.
def test_generate_uuid_from_api(monkeypatch):
    app = make_app()
    expected_uuid = uuid.uuid1()
    mock_api(monkeypatch, expected_uuid)

    result = app.generate_uuid()

    assert result == str(expected_uuid)
    assert uuid.UUID(result).version == 1


# Check that a local UUID is created when the API fails.
def test_generate_uuid_fallback(monkeypatch):
    app = make_app()
    fallback_uuid = uuid.uuid1()

    # Pretend that the API connection has failed.
    monkeypatch.setattr(
        main.requests,
        "get",
        Mock(side_effect=main.requests.RequestException("Connection failed"))
    )
    monkeypatch.setattr(
        main.uuid_module,
        "uuid1",
        lambda: fallback_uuid
    )

    result = app.generate_uuid()

    assert result == str(fallback_uuid)
    assert uuid.UUID(result).version == 1


# Check that a UUID v4 from the API is rejected.
def test_generate_uuid_rejects_wrong_version(monkeypatch):
    app = make_app()
    wrong_uuid = uuid.uuid4()
    fallback_uuid = uuid.uuid1()
    mock_api(monkeypatch, wrong_uuid)

    monkeypatch.setattr(
        main.uuid_module,
        "uuid1",
        lambda: fallback_uuid
    )

    result = app.generate_uuid()

    assert result == str(fallback_uuid)
    assert uuid.UUID(result).version == 1


# Check UUID generation and error-log writing together.
def test_error_log_is_created_with_uuid(monkeypatch, tmp_path):
    app = make_app()
    expected_uuid = uuid.uuid1()
    mock_api(monkeypatch, expected_uuid)

    # Use a temporary folder so the test does not change the real Error Logs folder.
    monkeypatch.setattr(
        app,
        "get_error_log_directory",
        lambda: str(tmp_path)
    )

    app.append_to_current_log("Sample validation error", "ERROR")

    log_file = Path(app.current_validation_log_file)
    log_content = log_file.read_text(encoding="utf-8")

    assert log_file.exists()
    assert log_file.name.startswith("error_log_")
    assert str(expected_uuid) in log_file.name
    assert "Sample validation error" in log_content


