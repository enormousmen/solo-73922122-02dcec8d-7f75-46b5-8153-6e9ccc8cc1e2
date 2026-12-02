"""Flask 路由层：页面 + JSON API。

所有状态都在 :class:`app.engine.LockDrill` 单例中（内存、线程安全）。
生产 / Compose 用 gunicorn 单 worker + gthread 运行 ``wsgi:app``，
保证锁引擎状态唯一且请求可并发。
"""

from __future__ import annotations

from flask import Flask, jsonify, render_template, request

from .engine import EngineError, LockDrill


def create_app(preload_classic: bool = True) -> Flask:
    app = Flask(__name__)
    app.config["JSON_AS_ASCII"] = False  # Flask 3 中由 app.json 控制，下面再设置

    try:
        app.json.ensure_ascii = False
    except AttributeError:  # 极旧版本兜底
        app.config["JSON_AS_ASCII"] = False

    engine = LockDrill()
    if preload_classic:
        # 打开页面即是题目描述的开场：T1/T2 各锁一行、互等对方放锁。
        engine.load_classic_scenario()
    app.extensions["lock_drill_engine"] = engine

    # ------------------------------------------------------------------ page

    @app.get("/")
    def index():
        return render_template("index.html", max_transactions=4)

    @app.get("/api/health")
    def health():
        return jsonify({"ok": True, "service": "inventory-row-lock-drill"})

    # ----------------------------------------------------------------- state

    @app.get("/api/state")
    def get_state():
        return jsonify({"ok": True, "state": engine.snapshot()})

    @app.post("/api/reset")
    def reset():
        engine.reset()
        return jsonify({"ok": True, "state": engine.snapshot(), "message": "演练已重置为干净初始状态。"})

    @app.post("/api/scenario/classic")
    def scenario_classic():
        state = engine.load_classic_scenario()
        return jsonify({"ok": True, "state": state, "message": "已载入经典互锁场景：T1↔T2 等待环。"})

    @app.post("/api/scenario/fifo")
    def scenario_fifo():
        state = engine.load_fifo_scenario()
        return jsonify({"ok": True, "state": state, "message": "已载入 FIFO 排队场景：T1 持锁，T2/T3/T4 排队。"})

    # ------------------------------------------------------------ transactions

    @app.post("/api/transactions")
    def open_transaction():
        try:
            tx = engine.open_transaction()
            return jsonify({"ok": True, "tx_id": tx.tx_id, "state": engine.snapshot()})
        except EngineError as e:
            return _engine_error(e)

    @app.post("/api/transactions/<tx_id>/modify")
    def modify(tx_id: str):
        body = request.get_json(silent=True) or {}
        row_id = body.get("row_id")
        delta = body.get("delta")
        if not isinstance(row_id, str):
            return jsonify({"ok": False, "error": {"code": "bad_request", "message": "缺少 row_id。"}}), 400
        try:
            delta_int = int(delta)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": {"code": "bad_delta",
                                                  "message": "delta 必须是整数。"}}), 400
        try:
            result = engine.modify(tx_id, row_id, delta_int)
            return jsonify({"ok": True, "result": result, "state": engine.snapshot()})
        except EngineError as e:
            return _engine_error(e)

    @app.post("/api/transactions/<tx_id>/commit")
    def commit(tx_id: str):
        try:
            result = engine.commit(tx_id)
            return jsonify({"ok": True, "result": result, "state": engine.snapshot()})
        except EngineError as e:
            return _engine_error(e)

    @app.post("/api/transactions/<tx_id>/rollback")
    def rollback(tx_id: str):
        try:
            result = engine.rollback(tx_id, reason="user")
            return jsonify({"ok": True, "result": result, "state": engine.snapshot()})
        except EngineError as e:
            return _engine_error(e)

    # -------------------------------------------------------------- diagnosis

    @app.post("/api/diagnose")
    def diagnose():
        cycles = engine.find_cycles()
        return jsonify({"ok": True, "cycles": cycles, "state": engine.snapshot()})

    @app.post("/api/diagnose/confirm")
    def confirm_diagnosis():
        body = request.get_json(silent=True) or {}
        fingerprint = body.get("fingerprint")
        recommended = body.get("recommended")
        if not isinstance(fingerprint, list) or not fingerprint:
            return jsonify({"ok": False, "error": {
                "code": "bad_request", "message": "缺少诊断指纹 fingerprint（环内等待关系列表）。"}}), 400
        # 归一化为 [[waiter, row, holder], ...]
        fp: list = []
        for item in fingerprint:
            if isinstance(item, (list, tuple)) and len(item) == 3:
                fp.append([str(item[0]), str(item[1]), str(item[2])])
            elif isinstance(item, dict) and all(k in item for k in ("waiter", "row", "holder")):
                fp.append([str(item["waiter"]), str(item["row"]), str(item["holder"])])
            else:
                return jsonify({"ok": False, "error": {
                    "code": "bad_request", "message": "指纹项必须是 [等待者, 行, 持锁者] 三元组。"}}), 400
        try:
            result = engine.confirm_recommendation(fp, recommended=str(recommended) if recommended else None,
                                                   actor="web")
        except EngineError as e:
            return _engine_error(e)
        if not result.get("ok"):
            # 建议过期：HTTP 409，携带当前环，前端提示重新诊断；引擎未做任何改动。
            return jsonify(result), 409
        return jsonify(result)

    # ----------------------------------------------------------------- errors

    @app.errorhandler(404)
    def not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": {"code": "not_found", "message": f"接口不存在：{request.path}"}}), 404
        return render_template("index.html", max_transactions=4), 404

    @app.errorhandler(500)
    def internal_error(err):  # pragma: no cover - 兜底
        app.logger.exception("internal error: %s", err)
        return jsonify({"ok": False, "error": {"code": "internal", "message": "服务器内部错误，详见日志。"}}), 500

    return app


def _engine_error(e: EngineError):
    return jsonify({"ok": False, "error": {"code": e.code, "message": e.message}}), e.http_status
