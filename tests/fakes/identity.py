"""Identity providers behind the real SDKs: azure-identity, botocore and google-auth, no network.

Only the HTTP layer of each SDK is replaced, so the SDK's own token cache is the real one. That
cache is the point: a fake credential that mints a token on every call hides it, and hid that
asking the same SDK object again after a rejection returns the rejected token (ADR-0038).
"""

import datetime as dt
import json
import os
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from types import TracebackType
from typing import Any, Self

import azure.identity
import botocore.awsrequest
import botocore.httpsession
import google.auth.transport.requests
import pytest
from azure.core.pipeline.transport import HttpTransport
from botocore.compat import HTTPHeaders
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

TOKEN = "fake-cloud-token"  # noqa: S105  # pragma: allowlist secret
LIFETIME_S = 6 * 3600
AUTHORITY = "https://login.microsoftonline.com/fake-tenant"
CLOUD_ENV = ("AZURE_", "IDENTITY_", "MSI_", "IMDS_", "AWS_", "GOOGLE_", "GCE_", "CLOUDSDK_")


class Idp:
    """The identity provider: numbered tokens, who asked (thread), and what it does when asked."""

    def __init__(self) -> None:
        self.issued = 0  # requests that were answered with credentials
        self.threads: list[int] = []
        self.sticky = False  # an endpoint with a cache of its own: the same token every time
        self.on_issue: Callable[[], None] = lambda: None  # block or raise here
        self._lock = threading.Lock()

    def issue(self) -> str:
        with self._lock:
            self.threads.append(threading.get_ident())
        self.on_issue()
        with self._lock:
            self.issued += 1
            return f"{TOKEN}-{1 if self.sticky else self.issued}"

    @property
    def expires(self) -> dt.datetime:
        return dt.datetime.now(dt.UTC) + dt.timedelta(seconds=LIFETIME_S)


# --- azure-identity -----------------------------------------------------------------------------


class _AzureResponse:
    block_size, content_type, reason, status_code = 4096, "application/json", "OK", 200

    def __init__(self, request: object, data: Mapping[str, object]) -> None:
        self.request, self._raw = request, json.dumps(data).encode()
        self.headers = {"content-type": "application/json"}

    @property
    def content(self) -> bytes:
        return self._raw

    def body(self) -> bytes:
        return self._raw

    def read(self) -> bytes:
        return self._raw

    def text(self, encoding: str | None = None) -> str:
        return self._raw.decode()

    def json(self) -> object:
        return json.loads(self._raw)


class AzureTransport(HttpTransport[Any, Any], AbstractContextManager["AzureTransport"]):
    """Entra's token endpoint and the managed identity endpoints, for a real credential."""

    def __init__(self, idp: Idp) -> None:
        self._idp = idp

    def open(self) -> None: ...

    def close(self) -> None: ...

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None = None,
        value: BaseException | None = None,
        trace: TracebackType | None = None,
    ) -> None: ...

    def send(self, request: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - azure-core's own shape
        if ".well-known" in request.url or "discovery/instance" in request.url:
            return _AzureResponse(
                request,
                {
                    "token_endpoint": f"{AUTHORITY}/oauth2/v2.0/token",
                    "authorization_endpoint": f"{AUTHORITY}/oauth2/v2.0/authorize",
                    "issuer": f"{AUTHORITY}/v2.0",
                    "tenant_discovery_endpoint": f"{AUTHORITY}/v2.0/.well-known/openid",
                    "metadata": [],
                },
            )
        if "/metadata/identity" in request.url and "Metadata" not in request.headers:
            return _AzureResponse(request, {"error": "invalid_request"})  # the chain's IMDS probe
        data = {
            "access_token": self._idp.issue(),
            "expires_in": LIFETIME_S,
            "expires_on": str(int(time.time()) + LIFETIME_S),
            "resource": "r",
            "token_type": "Bearer",
        }
        return _AzureResponse(request, data)


def use_azure(monkeypatch: pytest.MonkeyPatch, idp: Idp) -> None:
    """`azure.identity.DefaultAzureCredential` is the real one, on the fake transport."""
    real = azure.identity.DefaultAzureCredential

    def make() -> azure.identity.DefaultAzureCredential:
        return real(transport=AzureTransport(idp), disable_instance_discovery=True)

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", make)


def _self_signed(path: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path.write_bytes(pem + cert.public_bytes(serialization.Encoding.PEM))


def azure_env(kind: str, tmp: Path) -> dict[str, str]:
    """The environment that makes `DefaultAzureCredential` use one kind of identity."""
    app = {"AZURE_TENANT_ID": "fake-tenant", "AZURE_CLIENT_ID": "fake-client"}
    prod = {"AZURE_TOKEN_CREDENTIALS": "prod"}
    if kind == "client_secret":
        return prod | app | {"AZURE_CLIENT_SECRET": "fake-secret"}  # pragma: allowlist secret
    if kind == "certificate":
        _self_signed(tmp / "cert.pem")
        return prod | app | {"AZURE_CLIENT_CERTIFICATE_PATH": str(tmp / "cert.pem")}
    if kind == "workload_identity":
        (tmp / "federated").write_text("fake.federated.assertion")
        return prod | app | {"AZURE_FEDERATED_TOKEN_FILE": str(tmp / "federated")}
    if kind == "managed_identity_vm":
        return prod
    if kind == "managed_identity_app_service":
        return prod | {
            "IDENTITY_ENDPOINT": "http://localhost/msi",
            "IDENTITY_HEADER": "fake-header",
        }
    raise AssertionError(kind)


AZURE_KINDS = (
    "client_secret",
    "certificate",
    "workload_identity",
    "managed_identity_vm",
    "managed_identity_app_service",
)


# --- botocore -----------------------------------------------------------------------------------


def _sts_xml(action: str, idp: Idp, key: str) -> bytes:
    return (
        f'<{action}Response xmlns="https://sts.amazonaws.com/doc/2011-06-15/"><{action}Result>'
        f"<Credentials><AccessKeyId>{key}</AccessKeyId><SecretAccessKey>fake</SecretAccessKey>"
        f"<SessionToken>fake</SessionToken><Expiration>{idp.expires.isoformat()}</Expiration>"
        "</Credentials><AssumedRoleUser><AssumedRoleId>AROAFAKE:s</AssumedRoleId>"
        "<Arn>arn:aws:sts::000000000000:assumed-role/fake/s</Arn></AssumedRoleUser>"
        f"</{action}Result></{action}Response>"
    ).encode()


def use_aws(monkeypatch: pytest.MonkeyPatch, idp: Idp) -> None:
    """Every botocore HTTP call (STS, container and instance metadata) is answered by `idp`."""

    def send(_: object, request: Any) -> Any:  # noqa: ANN401 - botocore's prepared request
        body = request.body.decode() if isinstance(request.body, bytes) else request.body or ""
        if "Action=AssumeRole" in body:
            web = "WithWebIdentity" in body
            action = "AssumeRoleWithWebIdentity" if web else "AssumeRole"
            return answer(request, _sts_xml(action, idp, idp.issue()))
        if request.url.endswith("/latest/api/token"):
            return answer(request, b"fake-imds-token")
        if request.url.endswith("/meta-data/iam/security-credentials/"):
            return answer(request, b"fake-role")
        keys = {
            "Code": "Success",
            "AccessKeyId": idp.issue(),
            "SecretAccessKey": "fake",  # pragma: allowlist secret
            "Token": "fake",
            "Expiration": idp.expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return answer(request, json.dumps(keys).encode())

    def answer(request: Any, raw: bytes) -> Any:  # noqa: ANN401 - botocore's response
        response = botocore.awsrequest.AWSResponse(request.url, 200, HTTPHeaders(), None)
        vars(response)["_content"] = raw
        return response

    monkeypatch.setattr(botocore.httpsession.URLLib3Session, "send", send)


def aws_env(kind: str, tmp: Path) -> dict[str, str]:
    """The environment that makes the standard AWS chain use one kind of credentials."""
    config = tmp / "aws-config"
    base = {
        "AWS_CONFIG_FILE": str(config),
        "AWS_SHARED_CREDENTIALS_FILE": str(tmp / "aws-credentials"),
        "AWS_DEFAULT_REGION": "eu-west-1",
    }
    keys = "aws_access_key_id = fake\naws_secret_access_key = fake\n"  # pragma: allowlist secret
    role = "role_arn = arn:aws:iam::000000000000:role/fake\n"
    text = ""
    if kind == "assume_role_profile":
        text = f"[profile base]\n{keys}[default]\n{role}source_profile = base\n"
    elif kind == "web_identity":
        (tmp / "web-token").write_text("fake.web.token")
        base |= {
            "AWS_ROLE_ARN": "arn:aws:iam::000000000000:role/fake",
            "AWS_WEB_IDENTITY_TOKEN_FILE": str(tmp / "web-token"),
        }
    elif kind == "task_role":
        base |= {"AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/fake"}
    elif kind == "credential_process":
        text = f"[default]\ncredential_process = {_process(tmp)}\n"
    elif kind != "instance_role":
        raise AssertionError(kind)
    config.write_text(text)
    return base


AWS_KINDS = ("assume_role_profile", "web_identity", "task_role", "instance_role")


def _process(tmp: Path) -> str:
    """A real `credential_process`: a numbered key each time it runs."""
    script, count = tmp / "process.sh", tmp / "count"
    count.write_text("0")
    script.write_text(
        f"#!/bin/sh\nn=$(($(cat {count}) + 1)); echo $n > {count}\n"
        f'echo "{{\\"Version\\": 1, \\"AccessKeyId\\": \\"{TOKEN}-$n\\", '
        '\\"SecretAccessKey\\": \\"fake\\", \\"SessionToken\\": \\"fake\\", '
        '\\"Expiration\\": \\"2099-01-01T00:00:00Z\\"}"\n'
    )
    script.chmod(0o700)
    return str(script)


# --- google-auth --------------------------------------------------------------------------------


class _GoogleResponse:
    status = 200

    def __init__(self, data: Mapping[str, object] | str, kind: str) -> None:
        self.data = (data if isinstance(data, str) else json.dumps(data)).encode()
        self.headers = {"metadata-flavor": "Google", "content-type": kind}


def use_google(monkeypatch: pytest.MonkeyPatch, idp: Idp) -> None:
    """Every google-auth HTTP call (token endpoints, STS, the metadata server) is `idp`'s."""

    class Request:
        def __init__(self, *args: object, **kwargs: object) -> None: ...

        def __call__(self, url: str, *args: object, **kwargs: object) -> _GoogleResponse:
            metadata = "computeMetadata" in url or url.startswith("http://169.254.")
            if metadata and "service-accounts" not in url:
                return _GoogleResponse("demo-project", "text/plain")
            if metadata and "/token" not in url:
                meta = {"email": "fake", "scopes": ["s"], "aliases": ["default"]}
                return _GoogleResponse(meta, "application/json")
            token = {
                "access_token": idp.issue(),
                "expires_in": LIFETIME_S,
                "token_type": "Bearer",
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
            }
            return _GoogleResponse(token, "application/json")

    monkeypatch.setattr(google.auth.transport.requests, "Request", Request)


def google_key(kind: str, tmp: Path) -> str:
    """A credentials file of `kind`, as JSON text."""
    if kind == "service_account":
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        return json.dumps(
            {
                "type": "service_account",
                "project_id": "demo-project",
                "private_key_id": "fake",
                "private_key": pem.decode(),
                "client_email": "fake@demo-project.iam.gserviceaccount.com",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        )
    if kind == "authorized_user":
        user = {"type": "authorized_user", "client_id": "fake", "client_secret": "fake"}
        return json.dumps(user | {"refresh_token": "fake"})
    (tmp / "subject").write_text("fake.subject.token")
    return json.dumps(
        {
            "type": "external_account",
            "audience": "//iam.googleapis.com/projects/1/locations/global/workloadIdentityPools/p",
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "token_url": "https://sts.googleapis.com/v1/token",
            "credential_source": {"file": str(tmp / "subject")},
        }
    )


def google_kind_with(field: str) -> str:
    """The kind of credentials file that has `field`."""
    kinds = {"client_id": "authorized_user", "account": "authorized_user"}
    return (kinds | {"audience": "external_account"}).get(field, "service_account")


def other_identity(file: str, field: str) -> str:
    """The credentials file `file`, with another `field`."""
    info = json.loads(file)
    return json.dumps(info | {field: str(info.get(field, "")).replace("f", "g") + "2"})


def adc_env(kind: str, tmp: Path) -> dict[str, str]:
    """The environment that makes `google.auth.default()` find one kind of credentials."""
    env = {"GOOGLE_CLOUD_PROJECT": "demo-project"}
    if kind != "metadata_server":
        (tmp / "adc.json").write_text(google_key(kind, tmp))
        env["GOOGLE_APPLICATION_CREDENTIALS"] = str(tmp / "adc.json")
    return env


ADC_KINDS = ("service_account", "authorized_user", "external_account", "metadata_server")


def clean_env(monkeypatch: pytest.MonkeyPatch, tmp: Path) -> None:
    """No cloud identity of the developer's machine, and no config file of theirs either."""
    for name in list(os.environ):
        if name.startswith(CLOUD_ENV):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp))
    monkeypatch.setenv("CLOUDSDK_CONFIG", str(tmp / "gcloud"))


def set_env(monkeypatch: pytest.MonkeyPatch, env: Mapping[str, str]) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
