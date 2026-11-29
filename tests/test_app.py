# -*- coding: utf-8 -*-
"""自测：换报、校验退回、核查快照与版号一致性；交割重建、核对与发布。"""
import io
import os
import sys
from datetime import date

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


# ---------------------------------------------------------------- 交割重建

def upload_deliveries(client, filename, start_date):
    with open(os.path.join(SAMPLES, filename), "rb") as f:
        data = {"file": (io.BytesIO(f.read()), filename), "start_date": start_date}
        return client.post("/rebuild", data=data,
                           content_type="multipart/form-data",
                           follow_redirects=False)


def test_rebuild_publish_flow(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")

    # 起算日 2024-06-01，上传乱序交割 CSV → 生成待核对草稿
    r = upload_deliveries(client, "deliveries_v1.csv", "2024-06-01")
    assert r.status_code == 302 and "/rebuild/1" in r.headers["Location"]

    html = client.get("/rebuild/1").data.decode()
    assert "待核对" in html and "v1" in html          # 所据控股版 v1
    # 当日多笔按唯一顺序串接：JD-002 在 JD-004 之前，仅最后一笔结果生效
    assert "JD-002：E301 → E500，JD-004：E500 → E600" in html
    # 生成区间：E201 自 2024-07-01 起受 E600 控股；E102 失去控股方后次年再被 E800 控股
    assert "E600" in html and "2024-07-01" in html and "2025-01-10" in html
    # 起算日前历史保留/截断后与生成段合并：E101←E201 [2023-01-01, 2024-09-01)
    assert "2023-01-01" in html and "2024-09-01" in html

    # 核对期间照常查标包（仍用现行 v1）
    html = client.get("/package/PKG-001").data.decode()
    assert "控股历史 <b>v1</b>" in html and "E102 → E201" in html

    # 发布 → 控股表升为 v2，核查按重建后的历史
    r = client.post("/rebuild/1/publish", follow_redirects=True)
    assert "已发布".encode() in r.data and "v2".encode() in r.data
    html = client.get("/package/PKG-001").data.decode()
    assert "控股历史 <b>v2</b>" in html
    assert "E101 → E201 → E301 → E800" in html
    assert "E201 → E301 → E800" in html
    assert "E102（自身，无上级）" in html      # 2024-06-15 起 E102 无控股方
    html = client.get("/package/PKG-003").data.decode()
    assert "E102 → E800" in html and "E301 → E800" in html
    assert "共用最终控股方" in html
    # 起算日前的历史照原表保留：PKG-002（2023-12-20）不变
    html = client.get("/package/PKG-002").data.decode()
    assert "E101 → E201 → E301 → E900" in html


def test_rebuild_bad_deliveries_fail_with_enterprise_and_date(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")
    r = upload_deliveries(client, "deliveries_bad.csv", "2024-06-01")
    assert "/rebuild" == r.headers["Location"].rstrip("/") or "/rebuild" in r.headers["Location"]
    html = client.get("/rebuild").data.decode()
    # 无法串接与顺序不唯一均指出企业和日期；重建失败留记录
    assert "2024-06-20" in html and "E201" in html and "无法从交割前状态" in html
    assert "2024-06-25" in html and "E301" in html and "顺序不唯一" in html
    assert "重建失败" in html
    # 核查仍用现行表（v1）
    html = client.get("/package/PKG-001").data.decode()
    assert "控股历史 <b>v1</b>" in html and "E102 → E201" in html


def test_rebuild_stale_publish_refused(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")
    r = upload_deliveries(client, "deliveries_v1.csv", "2024-06-01")
    rid = r.headers["Location"].rstrip("/").rsplit("/", 1)[-1]

    # 核对期间他人换报控股表 → 所据版被换下
    upload(client, "control", "control_v2.csv")
    html = client.get(f"/rebuild/{rid}").data.decode()
    assert "所据控股版已换下" in html

    r = client.post(f"/rebuild/{rid}/publish", follow_redirects=True)
    html = r.data.decode()
    assert "已换下" in html and "重新生成" in html
    # 核查仍用现行表（换报后的 v2，而非重建草稿）
    html = client.get("/package/PKG-001").data.decode()
    assert "控股历史 <b>v2</b>" in html and "E102（自身，无上级）" in html


def test_rebuild_without_base_table(client):
    # 无现行控股表时基于空表重建；期间若有人换报则发布被拒
    csv_text = "交割号,交割日,子公司,交割前控股方,交割后控股方\nN1,2024-01-05,X,,Y\n"
    data = {"file": (io.BytesIO(csv_text.encode()), "d.csv"), "start_date": "2024-01-01"}
    r = client.post("/rebuild", data=data, content_type="multipart/form-data")
    assert "/rebuild/1" in r.headers["Location"]
    html = client.get("/rebuild/1").data.decode()
    assert "空表" in html and "2024-01-05" in html

    load_sample(client, "control_v1")          # 核对期间控股表被换报
    r = client.post("/rebuild/1/publish", follow_redirects=True)
    assert "重新生成".encode() in r.data

    # 重新生成（基于 v1）即可发布
    data = {"file": (io.BytesIO(csv_text.encode()), "d.csv"), "start_date": "2024-01-01"}
    r = client.post("/rebuild", data=data, content_type="multipart/form-data")
    assert "/rebuild/2" in r.headers["Location"]
    r = client.post("/rebuild/2/publish", follow_redirects=True)
    assert "已发布".encode() in r.data
    html = client.get("/").data.decode()
    assert "v2" in html                        # 控股表升为 v2


def test_rebuild_unit_rules():
    """单元级：交割号唯一、每日八笔上限、早于起算日、结果控股环沿用校验。"""
    # 交割号重复
    recs = [
        {"delivery_no": "A1", "delivery_date": "2024-01-02", "subsidiary": "X",
         "before": "", "after": "Y", "_lineno": 2},
        {"delivery_no": "A1", "delivery_date": "2024-01-03", "subsidiary": "X",
         "before": "Y", "after": "", "_lineno": 3},
    ]
    deliveries, errors = app_module.parse_deliveries(recs)
    assert any("A1" in e and "重复" in e for e in errors)

    # 同一子公司一天超过八笔
    recs = [
        {"delivery_no": f"B{i}", "delivery_date": "2024-01-02", "subsidiary": "X",
         "before": "", "after": "Y", "_lineno": i + 1}
        for i in range(9)
    ]
    deliveries, errors = app_module.parse_deliveries(recs)
    assert errors == []
    rows, log, errors = app_module.rebuild_control(date(2024, 1, 1), deliveries, [])
    assert rows is None
    assert any("2024-01-02" in e and "X" in e and "8" in e for e in errors)

    # 交割日早于起算日
    recs = [{"delivery_no": "C1", "delivery_date": "2023-12-31", "subsidiary": "X",
             "before": "", "after": "Y", "_lineno": 2}]
    deliveries, errors = app_module.parse_deliveries(recs)
    rows, log, errors = app_module.rebuild_control(date(2024, 1, 1), deliveries, [])
    assert rows is None and any("早于起算日" in e and "C1" in e for e in errors)

    # 重建结果形成控股环 → 沿用控股表校验退回
    recs = [
        {"delivery_no": "D1", "delivery_date": "2024-06-10", "subsidiary": "E301",
         "before": "E900", "after": "E800", "_lineno": 2},
        {"delivery_no": "D2", "delivery_date": "2024-06-10", "subsidiary": "E800",
         "before": "", "after": "E301", "_lineno": 3},
    ]
    deliveries, errors = app_module.parse_deliveries(recs)
    base = [{"sub": "E301", "ctl": "E900", "start": date(2020, 1, 1), "end": None}]
    rows, log, errors = app_module.rebuild_control(date(2024, 6, 1), deliveries, base)
    assert rows is None
    assert any("2024-06-10" in e and "控股环" in e for e in errors)

    # 串接：乱序两笔按唯一顺序链接，仅最后一笔结果生效
    recs = [
        {"delivery_no": "E2", "delivery_date": "2024-01-03", "subsidiary": "X",
         "before": "Y", "after": "Z", "_lineno": 3},
        {"delivery_no": "E1", "delivery_date": "2024-01-03", "subsidiary": "X",
         "before": "", "after": "Y", "_lineno": 2},
    ]
    deliveries, errors = app_module.parse_deliveries(recs)
    rows, log, errors = app_module.rebuild_control(date(2024, 1, 1), deliveries, [])
    assert errors == []
    assert log[0]["steps"][0]["no"] == "E1" and log[0]["result"] == "Z"
    assert [(r["sub"], r["ctl"], r["start"], r["end"]) for r in rows] == [
        ("X", "Z", date(2024, 1, 3), None)]
