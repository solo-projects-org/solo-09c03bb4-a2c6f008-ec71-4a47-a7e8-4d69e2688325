# -*- coding: utf-8 -*-
"""自测：换报、校验退回、核查快照与版号一致性。"""
import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DB", str(tmp_path / "test.db"))
    app_module.init_db()
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


def load_sample(client, name):
    return client.post(f"/load_sample/{name}", follow_redirects=True)


def upload(client, table, filename):
    with open(os.path.join(SAMPLES, filename), "rb") as f:
        data = {"file": (io.BytesIO(f.read()), filename)}
        return client.post(f"/upload/{table}", data=data,
                           content_type="multipart/form-data",
                           follow_redirects=True)


def test_sample_load_and_review(client):
    r = load_sample(client, "ledger_v1")
    assert r.status_code == 200 and "换报成功".encode() in r.data
    r = load_sample(client, "control_v1")
    assert "换报成功".encode() in r.data

    r = client.get("/package/PKG-001")
    assert r.status_code == 200
    html = r.data.decode()
    # 三家投标方共用最终控股方 E900，控股链逐级完整
    assert "E101 → E201 → E301 → E900" in html
    assert "E102 → E201 → E301 → E900" in html
    assert "E201 → E301 → E900" in html
    assert "共用最终控股方" in html
    # 版号须展示且为当前生效版本
    assert "v1" in html


def test_control_replace_rewrites_history_for_old_packages(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")
    r = upload(client, "control", "control_v2.csv")
    assert "v2".encode() in r.data

    # 重查旧标包：使用更正后的历史
    html = client.get("/package/PKG-001").data.decode()
    assert "E102 → E201" not in html          # E102 开标日已无上级
    assert "E102（自身，无上级）" in html
    assert "E101 → E201 → E301 → E900" in html
    assert "控股历史 <b>v2</b>" in html and "开标台账 <b>v1</b>" in html

    # 跨年区间：E301 自 2025-01-01 起改受 E800 控制
    html = client.get("/package/PKG-003").data.decode()
    assert "E102 → E201 → E301 → E800" in html
    assert "E301 → E800" in html
    # PKG-002 开标日 2023-12-20 仍指向 E900
    html = client.get("/package/PKG-002").data.decode()
    assert "E101 → E201 → E301 → E900" in html


def test_bad_control_rejected_with_date_and_enterprise(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")
    upload(client, "control", "control_v2.csv")   # 当前 v2
    r = upload(client, "control", "control_bad.csv")
    html = r.data.decode()
    # 冲突注明日期和企业；控股环注明日期和环上企业；旧表保留
    assert "2024-06-01" in html and "E101" in html and "E201、E202" in html
    assert "2023-06-01" in html and "控股环 E201 → E203 → E201" in html
    assert "退回" in html and "旧表继续生效" in html
    # 当前生效版仍是 v2，核查结果不变
    html = client.get("/package/PKG-001").data.decode()
    assert "控股历史 <b>v2</b>" in html
    assert "E102（自身，无上级）" in html


def test_ledger_replace_and_versions_on_review(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")
    r = upload(client, "ledger", "ledger_v2.csv")
    assert "v2".encode() in r.data
    html = client.get("/").data.decode()
    assert "PKG-004" in html
    html = client.get("/package/PKG-004").data.decode()
    assert "开标台账 <b>v2</b>" in html and "控股历史 <b>v1</b>" in html
    assert "未发现共用最终控股方" in html   # E101 开标日无上级，E301→E900


def test_cross_year_overlap_and_boundary_rules(client):
    """单元级：跨年区间重叠、含首不含尾边界、环检测。"""
    recs = [
        {"subsidiary": "A", "controller": "B", "start_date": "2023-01-01",
         "end_date": "2025-01-01", "_lineno": 2},
        {"subsidiary": "A", "controller": "C", "start_date": "2024-06-01",
         "end_date": "2024-07-01", "_lineno": 3},
    ]
    rows, errors = app_module.validate_control(recs)
    assert rows is None
    assert any("2024-06-01" in e and "A" in e and "B" in e and "C" in e for e in errors)

    # 首尾相接 [2020,2025) [2025,∞) 不算冲突（含首不含尾）
    recs = [
        {"subsidiary": "A", "controller": "B", "start_date": "2020-01-01",
         "end_date": "2025-01-01", "_lineno": 2},
        {"subsidiary": "A", "controller": "C", "start_date": "2025-01-01",
         "end_date": "", "_lineno": 3},
    ]
    rows, errors = app_module.validate_control(recs)
    assert errors == [] and rows is not None

    # 环只在某段日期形成也要退回
    recs = [
        {"subsidiary": "A", "controller": "B", "start_date": "2022-01-01",
         "end_date": "2022-07-01", "_lineno": 2},
        {"subsidiary": "B", "controller": "A", "start_date": "2022-03-01",
         "end_date": "2022-09-01", "_lineno": 3},
    ]
    rows, errors = app_module.validate_control(recs)
    assert rows is None
    assert any("2022-03-01" in e and "控股环" in e for e in errors)


def test_review_requires_both_tables(client):
    r = client.get("/package/PKG-001", follow_redirects=True)
    assert "请先换报".encode() in r.data
    load_sample(client, "ledger_v1")
    r = client.get("/package/PKG-001", follow_redirects=True)
    assert "请先换报".encode() in r.data
