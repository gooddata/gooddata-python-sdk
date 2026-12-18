# (C) 2026 GoodData Corporation
"""`gd-a2a setup jwk`: register the key GoodData checks per-user JWTs with.

`register` and `rotate` read a certificate, never a private key. `certificate` reads a private
key in memory to sign a self-signed certificate of it; the key is not printed or sent.
"""

from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from gooddata_a2a_client._http import CLIENT_AGENT
from gooddata_a2a_client.errors import AuthRejected, ConfigError, TransientError

if TYPE_CHECKING:
    from gooddata_a2a_client.cli.main import Context

_ADMIN_HINT = "setup jwk needs the admin extra: pip install 'gooddata-a2a-client[admin]'"


def add_parser(commands: Any, common: argparse.ArgumentParser) -> None:
    """Register `setup jwk` and its subcommands on the top-level subparsers."""
    setup = commands.add_parser("setup", help="one-time organization setup (needs an org admin token)")
    kinds = setup.add_subparsers(dest="kind", metavar="KIND", required=True)
    jwk = kinds.add_parser("jwk", help="register, list, rotate or delete the JWK for per-user JWTs")
    actions = jwk.add_subparsers(dest="action", metavar="ACTION", required=True)

    generate = actions.add_parser("generate", help="write a development key and certificate (not for production)")
    generate.add_argument("--kid", required=True, help="the key id, also used in the file names")
    generate.add_argument("--dir", default=".", help="where to write the files (default: current directory)")
    generate.set_defaults(run=_generate)

    certificate = actions.add_parser("certificate", help="make a self-signed certificate of your private key")
    certificate.add_argument("--private-key", required=True, help="the RSA private key, PEM, unencrypted")
    certificate.add_argument("--out", required=True, help="where to write the certificate; must not exist")
    certificate.add_argument("--common-name", default="gooddata-a2a-client", help="the certificate's name")
    certificate.set_defaults(run=_certificate)

    register = actions.add_parser("register", parents=[common], help="create or replace a JWK from a certificate")
    register.add_argument("--kid", required=True, help="the key id your PerUserJwt signs with")
    register.add_argument("--cert", required=True, help="an X.509 certificate of the signing key, PEM")
    register.set_defaults(run=_register)

    listing = actions.add_parser("list", parents=[common], help="list the organization's JWKs")
    listing.add_argument("--json", action="store_true", help="print JSON")
    listing.set_defaults(run=_list)

    rotate = actions.add_parser("rotate", parents=[common], help="add a new key next to the old one")
    rotate.add_argument("--old-kid", required=True)
    rotate.add_argument("--new-kid", required=True)
    rotate.add_argument("--cert", required=True, help="an X.509 certificate of the new key, PEM")
    rotate.add_argument("--retire-old", action="store_true", help="delete the old key after adding the new one")
    rotate.set_defaults(run=_rotate)

    delete = actions.add_parser("delete", parents=[common], help="delete a JWK; its tokens stop working at once")
    delete.add_argument("--kid", required=True)
    delete.set_defaults(run=_delete)


def _generate(args: argparse.Namespace, ctx: Context) -> int:
    private_path, certificate_path = _admin().generate_dev_keypair(args.dir, args.kid)
    print(f"private key: {private_path}")
    print(f"certificate: {certificate_path}")
    print(f"next: gd-a2a setup jwk register --kid {args.kid} --cert {certificate_path}")
    return 0


def _certificate(args: argparse.Namespace, ctx: Context) -> int:
    admin = _admin()
    certificate = admin.self_signed_certificate(_read(args.private_key), common_name=args.common_name)
    out = Path(args.out)
    try:
        with out.open("xb") as file:
            file.write(certificate)
    except FileExistsError as error:
        raise ConfigError(detail=f"{out} exists; choose another path.") from error
    except OSError as error:
        raise ConfigError(detail=f"Cannot write {out}: {error.strerror}") from error
    print(f"certificate: {out}")
    return 0


def _register(args: argparse.Namespace, ctx: Context) -> int:
    admin, sdk = _sdk(args, ctx)
    certificate = _read(args.cert)
    outcome = _call(admin.register_jwk, sdk, args.kid, certificate)
    print(f"JWK {args.kid}: {getattr(outcome, 'value', outcome)}")
    return 0


def _list(args: argparse.Namespace, ctx: Context) -> int:
    admin, sdk = _sdk(args, ctx)
    infos = _call(admin.list_jwks, sdk)
    if args.json:
        print(json.dumps([info.model_dump() for info in infos], indent=2))
    elif not infos:
        print("No JWKs are registered.")
    else:
        for info in infos:
            print(f"{info.kid}  {info.alg}  {info.key_size} bits  n sha256 {info.n_sha256[:16]}")
    return 0


def _rotate(args: argparse.Namespace, ctx: Context) -> int:
    admin, sdk = _sdk(args, ctx)
    certificate = _read(args.cert)
    _call(
        admin.rotate_jwk,
        sdk,
        old_kid=args.old_kid,
        new_kid=args.new_kid,
        new_certificate_pem=certificate,
        retire_old=args.retire_old,
    )
    print(f"Registered {args.new_kid}.")
    if args.retire_old:
        print(f"Deleted {args.old_kid}.")
    else:
        print(
            f"Move your signer to {args.new_kid}; once no token signed with {args.old_kid} is in use, run: "
            f"gd-a2a setup jwk delete --kid {args.old_kid}"
        )
    return 0


def _delete(args: argparse.Namespace, ctx: Context) -> int:
    admin, sdk = _sdk(args, ctx)
    _call(admin.delete_jwk, sdk, args.kid)
    print(f"Deleted {args.kid}.")
    return 0


def _admin() -> ModuleType:
    try:
        return importlib.import_module("gooddata_a2a_client.admin")
    except ImportError as error:
        raise ConfigError(detail=_ADMIN_HINT) from error


def _sdk(args: argparse.Namespace, ctx: Context) -> tuple[ModuleType, Any]:
    admin = _admin()
    config = ctx.config(args)
    if config.token is None:
        raise ConfigError(detail="setup jwk needs an organization admin token in GOODDATA_TOKEN.")
    sdk_module = importlib.import_module("gooddata_sdk")
    return admin, sdk_module.GoodDataSdk.create(config.host, config.token.get_secret_value(), CLIENT_AGENT)


def _call(function: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return function(*args, **kwargs)
    except ConfigError:
        raise
    except Exception as error:
        status = getattr(error, "status", None)
        if status in (401, 403):
            raise AuthRejected(
                detail=f"GoodData refused the request (HTTP {status}); setup jwk needs an organization admin token."
            ) from error
        if status == 429 or (isinstance(status, int) and status >= 500):
            raise TransientError(detail=f"GoodData answered HTTP {status}.") from error
        if isinstance(status, int):
            # A refused certificate or a kid that exists already: say what GoodData said, not "busy".
            body = str(getattr(error, "body", None) or getattr(error, "reason", None) or "")[:300]
            raise ConfigError(detail=f"GoodData refused the request (HTTP {status}): {body}".rstrip(": ")) from error
        raise TransientError(detail=f"GoodData could not be reached ({type(error).__name__}).") from error


def _read(path: str) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as error:
        raise ConfigError(detail=f"Cannot read {path}: {error.strerror}") from error
