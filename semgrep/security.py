import pickle
import subprocess
import yaml
from django.db.models.expressions import RawSQL
from django.utils.html import format_html
from django.utils.safestring import mark_safe


def bad_sql(qs, user_input):
    # ruleid: django-raw-or-extra-sql
    qs.raw(f"SELECT * FROM t WHERE x = {user_input}")
    # ruleid: django-raw-or-extra-sql
    qs.extra(where=[user_input])
    # ruleid: django-raw-or-extra-sql
    RawSQL("SELECT 1", [])


def bad_mark_safe(text):
    # ruleid: django-mark-safe
    return mark_safe(f"<b>{text}</b>")


def ok_format_html(text):
    # ok: django-mark-safe
    return format_html("<b>{}</b>", text)


def bad_eval_exec(code):
    # ruleid: python-eval-or-exec
    eval(code)
    # ruleid: python-eval-or-exec
    exec(code)


def bad_pickle(blob):
    # ruleid: python-pickle-deserialization
    return pickle.loads(blob)


def bad_subprocess(cmd):
    # ruleid: subprocess-shell-true
    subprocess.run(cmd, shell=True, check=True)


def ok_subprocess(args):
    # ok: subprocess-shell-true
    subprocess.run(args, shell=False, check=True)


def bad_yaml(text):
    # ruleid: unsafe-yaml-load
    yaml.load(text)
    # ruleid: unsafe-yaml-load
    yaml.load(text, Loader=yaml.Loader)


def ok_yaml(text):
    # ok: unsafe-yaml-load
    yaml.safe_load(text)
    # ok: unsafe-yaml-load
    yaml.load(text, Loader=yaml.SafeLoader)


def bad_tls(requests, httpx):
    # ruleid: tls-verify-disabled
    requests.get("https://example.com", verify=False)
    # ruleid: tls-verify-disabled
    httpx.post("https://example.com", verify=False)


def ok_tls(requests, verify_ssl):
    # ok: tls-verify-disabled
    requests.get("https://example.com", verify=verify_ssl)
