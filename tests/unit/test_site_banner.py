# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

import contextlib
import pathlib
import unittest.mock as mock

import jinja2
import markupsafe
import pydantic
import pytest

import atr.admin as admin
import atr.cache as cache
import atr.models.sql as sql
import atr.storage.writers.banner as banner

_TEMPLATES = pathlib.Path(__file__).parents[2] / "atr" / "templates"


class _Permissive(jinja2.ChainableUndefined):
    # The layout calls many app globals that do not matter to the banner
    def __call__(self, *_args, **_kwargs):
        return self


def _writer(stored: sql.Banner | None = None) -> tuple[banner.FoundationAdmin, mock.Mock, mock.Mock]:
    write = mock.Mock()
    write.authorisation.asf_uid = "admin"
    write_as = mock.Mock()
    data = mock.Mock()
    data.commit = mock.AsyncMock()
    data.refresh = mock.AsyncMock()
    data.banner.return_value.demand = mock.AsyncMock(return_value=stored)
    return banner.FoundationAdmin(write, write_as, data), write_as, data


def _render_layout(**context) -> str:
    environment = jinja2.Environment(loader=jinja2.FileSystemLoader(_TEMPLATES), autoescape=True, undefined=_Permissive)
    return environment.get_template("layouts/base.html").render(**context)


def test_edit_form_defaults_to_info():
    edit_form = admin.EditBannerForm.model_validate(
        {"csrf_token": "csrf", "variant": "BANNER_SET", "banner_markdown": "Notice"}
    )
    assert edit_form.banner_level is sql.BannerLevel.INFO


def test_edit_form_rejects_unknown_level():
    with pytest.raises(pydantic.ValidationError):
        admin.EditBannerForm.model_validate(
            {"csrf_token": "csrf", "variant": "BANNER_SET", "banner_markdown": "x", "banner_level": "loud"}
        )


@pytest.mark.parametrize(
    ("level", "alert_class"),
    [
        (sql.BannerLevel.INFO, "alert-info"),
        (sql.BannerLevel.NEUTRAL, "alert-secondary"),
        (sql.BannerLevel.SUCCESS, "alert-success"),
        (sql.BannerLevel.WARNING, "alert-warning"),
        (sql.BannerLevel.DANGER, "alert-danger"),
    ],
)
def test_layout_renders_the_level_as_an_alert_class(level, alert_class):
    rendered = _render_layout(site_banner_html=markupsafe.Markup("<p>Notice</p>"), site_banner_class=level.alert_class)
    assert f'<div class="alert {alert_class} atr-site-banner"><p>Notice</p></div>' in rendered


def test_layout_renders_nothing_without_a_banner():
    assert "atr-site-banner" not in _render_layout(site_banner_html=None, site_banner_class="alert-danger")


def test_new_banner_rows_default_to_info():
    assert sql.Banner(markdown="x", asf_uid="u").level is sql.BannerLevel.INFO


def test_refresh_publishes_the_level(monkeypatch):
    app = mock.Mock()
    app.jinja_env.globals = {}
    monkeypatch.setattr(cache.asfquart, "app_or_none", lambda: app)
    cache.banner_refresh("**Production Software**", sql.BannerLevel.SUCCESS)
    assert app.jinja_env.globals["site_banner_class"] == "alert-success"
    assert "<strong>Production Software</strong>" in app.jinja_env.globals["site_banner_html"]


async def test_restore_keeps_the_restored_level():
    stored = sql.Banner(id=3, markdown="Old", asf_uid="other", level=sql.BannerLevel.WARNING)
    writer, write_as, data = _writer(stored)
    row = await writer.restore(3)
    assert (row.markdown, row.level, row.asf_uid) == ("Old", sql.BannerLevel.WARNING, "admin")
    data.add.assert_called_once_with(row)
    assert write_as.append_to_audit_log.call_args.kwargs["level"] == "warning"


async def test_set_current_records_the_level():
    writer, write_as, data = _writer()
    row = await writer.set_current("Notice", sql.BannerLevel.DANGER)
    assert row.level is sql.BannerLevel.DANGER
    data.add.assert_called_once_with(row)
    write_as.append_to_audit_log.assert_called_once_with(
        asf_uid="admin", banner_id=row.id, markdown="Notice", level="danger"
    )


async def test_system_banner_set_passes_the_level(monkeypatch):
    saved = sql.Banner(id=1, markdown="Notice", asf_uid="admin", level=sql.BannerLevel.SUCCESS)
    write = mock.Mock()
    write.as_foundation_admin.return_value.banner.set_current = mock.AsyncMock(return_value=saved)
    monkeypatch.setattr(admin.storage, "write", lambda _session: contextlib.nullcontext(write))
    monkeypatch.setattr(admin.quart, "flash", mock.AsyncMock())
    refresh = mock.Mock()
    monkeypatch.setattr(admin.cache, "banner_refresh", refresh)
    session = mock.Mock(redirect=mock.AsyncMock())
    edit_form = admin.EditBannerForm.model_validate(
        {"csrf_token": "csrf", "variant": "BANNER_SET", "banner_markdown": "Notice", "banner_level": "success"}
    )
    await admin._system_banner_set(session, edit_form)
    write.as_foundation_admin.return_value.banner.set_current.assert_awaited_once_with(
        "Notice", sql.BannerLevel.SUCCESS
    )
    refresh.assert_called_once_with("Notice", sql.BannerLevel.SUCCESS)
