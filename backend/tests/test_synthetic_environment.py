from __future__ import annotations

from scripts.synthetic_environment import remove_secret_environment


def test_synthetic_environment_removes_credentials_and_secret_file_paths() -> None:
    environment = {
        "PATH": "safe-path",
        "POSTGRES_TEST_URL": "postgresql://inherited-test-url",
        "SUPPORT_WORKFLOW_DATABASE_URL": "postgresql://configured-url",
        "JSM_API_TOKEN": "do-not-leak-token",
        "JSM_API_TOKEN_FILE": "C:/secret/token",
        "OLLAMA_API_KEY": "do-not-leak-api-key",
        "CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM_FILE": "C:/secret/key",
        "SMTP_PASSWORD": "do-not-leak-password",
        "AWS_ACCESS_KEY_ID": "do-not-leak-access-key",
        "PUBLIC_ORIGIN": "https://example.test",
    }

    removed = remove_secret_environment(environment)

    assert environment == {
        "PATH": "safe-path",
        "PUBLIC_ORIGIN": "https://example.test",
    }
    assert set(removed) == {
        "JSM_API_TOKEN",
        "JSM_API_TOKEN_FILE",
        "OLLAMA_API_KEY",
        "CONTROL_PLANE_SESSION_SIGNING_PRIVATE_KEY_PEM_FILE",
        "SMTP_PASSWORD",
        "AWS_ACCESS_KEY_ID",
        "POSTGRES_TEST_URL",
        "SUPPORT_WORKFLOW_DATABASE_URL",
    }
    assert "do-not-leak" not in repr(environment)
