"""Flask application factory and HTTP routes.

Every screen is also exposed as a JSON API under ``/api/...`` so the key
operations can be verified non-interactively (curl / pytest).
"""

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, url_for

from . import services
from .db import get_db, init_app, read_snapshot, reset_db
from .errors import ServiceError
from .importer import STATE_LABELS, parse_trial_csv


def create_app(test_config=None):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "dev-secret-change-me"
    if test_config:
        app.config.update(test_config)

    init_app(app)
    app.jinja_env.filters["state_label"] = lambda s: STATE_LABELS.get(s, s)

    # -- CLI ---------------------------------------------------------------
    @app.cli.command("reset-db")
    def reset_db_command():
        """Clear all data and recreate an empty database."""
        reset_db(app.config["DB_PATH"])
        click_echo("数据库已重置：原表与勘误记录均已清空。")

    @app.cli.command("show-db")
    def show_db_command():
        with app.app_context():
            conn = get_db()
            n_seg = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]
            n_w = conn.execute("SELECT COUNT(*) FROM withdrawals").fetchone()[0]
            click_echo(f"DB={app.config['DB_PATH']} 路段={n_seg} 勘误={n_w}")

    # -- Error handling ----------------------------------------------------
    @app.errorhandler(ServiceError)
    def handle_service_error(err):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": err.message}), err.status_code
        flash(err.message, "error")
        return redirect(request.referrer or url_for("index"))

    # -- HTML pages --------------------------------------------------------
    @app.route("/")
    def index():
        conn = get_db()
        imported = services.has_imported(conn)
        judgment = services.compute_current(conn) if imported else None
        withdrawals = services.list_withdrawals(conn)
        sheets = [
            dict(r)
            for r in conn.execute(
                "SELECT DISTINCT sheet_no FROM segments ORDER BY sheet_no"
            ).fetchall()
        ]
        return render_template(
            "index.html",
            imported=imported,
            judgment=judgment,
            withdrawals=withdrawals,
            sheets=sheets,
        )

    @app.route("/import", methods=["GET", "POST"])
    def import_csv():
        conn = get_db()
        if request.method == "POST":
            upload = request.files.get("csv_file")
            if upload is None or upload.filename == "":
                raise ServiceError("请选择要导入的 CSV 文件。", 400)
            rows = parse_trial_csv(upload.stream)
            services.import_segments(conn, rows)
            flash(f"原表已导入并固定，共 {len(rows)} 个路段。", "ok")
            return redirect(url_for("index"))
        return render_template("import.html", imported=services.has_imported(conn))

    @app.route("/withdraw", methods=["POST"])
    def withdraw():
        conn = get_db()
        record = services.withdraw_sheet(
            conn,
            request.form.get("sheet_no", ""),
            request.form.get("reason", ""),
        )
        if record.get("duplicate"):
            flash(
                f"检验单 {record['sheet_no']} 已撤回过，直接返回原勘误 "
                f"# {record['id']}，未生成新记录。",
                "warn",
            )
        else:
            flash(
                f"撤回与勘误已一并生效（#{record['id']}）：证据撤回 "
                f"{len(record['withdrawn_significant'])} 个显著路段、"
                f"{len(record['withdrawn_nonsignificant'])} 个不显著路段；"
                f"校正变化 {len(record['changed_significant'])} 个路段。",
                "ok",
            )
        return redirect(url_for("withdrawal_detail", withdrawal_id=record["id"]))

    @app.route("/withdrawals")
    def withdrawals():
        conn = get_db()
        return render_template(
            "withdrawals.html",
            withdrawals=services.list_withdrawals(conn),
        )

    @app.route("/withdrawals/<int:withdrawal_id>")
    def withdrawal_detail(withdrawal_id):
        conn = get_db()
        row = conn.execute(
            "SELECT * FROM withdrawals WHERE id = ?", (withdrawal_id,)
        ).fetchone()
        if row is None:
            abort(404)
        record = services._hydrate_withdrawal(row)
        return render_template("detail.html", w=record)

    @app.route("/sheets/<sheet_no>")
    def sheet_lookup(sheet_no):
        """Look up old errata by inspection sheet number."""
        conn = get_db()
        record = services.get_withdrawal_by_sheet(conn, sheet_no)
        if record is None:
            if request.path.startswith("/api/"):
                return (
                    jsonify({"ok": False, "error": f"单号 {sheet_no} 没有撤回/勘误记录。"}),
                    404,
                )
            flash(f"单号 {sheet_no} 没有撤回/勘误记录。", "error")
            return redirect(url_for("withdrawals"))
        return redirect(url_for("withdrawal_detail", withdrawal_id=record["id"]))

    @app.route("/sheets/<sheet_no>/judgment")
    def sheet_judgment(sheet_no):
        """Current judgment for one sheet, served from the query index.

        Reads only this sheet's rows plus O(log N) index records per segment,
        all inside one read snapshot — no whole-table recompute.
        """
        conn = get_db()
        with read_snapshot(conn):
            judgment = services.query_sheet(conn, sheet_no)
            erratum = services.get_withdrawal_by_sheet(conn, sheet_no)
        return render_template("sheet.html", j=judgment, erratum=erratum)

    # -- JSON API (for automated self-tests) -------------------------------
    @app.route("/api/state")
    def api_state():
        conn = get_db()
        if not services.has_imported(conn):
            return jsonify({"ok": True, "imported": False})
        judgment = services.compute_current(conn)
        return jsonify(
            {
                "ok": True,
                "imported": True,
                "total_tests": judgment["total_tests"],
                "alpha": judgment["alpha"],
                "available_count": judgment["available_count"],
                "missing_count": judgment["missing_count"],
                "segments": [v.to_dict() for v in judgment["segments"]],
                "withdrawals": [
                    {"id": w["id"], "sheet_no": w["sheet_no"], "reason": w["reason"]}
                    for w in services.list_withdrawals(conn)
                ],
            }
        )

    @app.route("/api/import", methods=["POST"])
    def api_import():
        conn = get_db()
        upload = request.files.get("csv_file")
        if upload is None or upload.filename == "":
            raise ServiceError("请上传字段名为 csv_file 的 CSV 文件。", 400)
        rows = parse_trial_csv(upload.stream)
        services.import_segments(conn, rows)
        return jsonify({"ok": True, "imported_rows": len(rows)}), 201

    @app.route("/api/withdraw", methods=["POST"])
    def api_withdraw():
        conn = get_db()
        payload = request.get_json(silent=True) or request.form
        record = services.withdraw_sheet(
            conn, payload.get("sheet_no", ""), payload.get("reason", "")
        )
        return jsonify({"ok": True, "erratum": record}), (
            200 if record.get("duplicate") else 201
        )

    @app.route("/api/withdrawals")
    def api_withdrawals():
        conn = get_db()
        return jsonify({"ok": True, "withdrawals": services.list_withdrawals(conn)})

    @app.route("/api/withdrawals/<int:withdrawal_id>")
    def api_withdrawal_detail(withdrawal_id):
        conn = get_db()
        row = conn.execute(
            "SELECT * FROM withdrawals WHERE id = ?", (withdrawal_id,)
        ).fetchone()
        if row is None:
            return jsonify({"ok": False, "error": "勘误不存在。"}), 404
        return jsonify({"ok": True, "erratum": services._hydrate_withdrawal(row)})

    @app.route("/api/sheets/<sheet_no>")
    def api_sheet_lookup(sheet_no):
        conn = get_db()
        record = services.get_withdrawal_by_sheet(conn, sheet_no)
        if record is None:
            return jsonify({"ok": False, "error": "该单号无勘误记录。"}), 404
        return jsonify({"ok": True, "erratum": record})

    @app.route("/api/sheets/<sheet_no>/judgment")
    def api_sheet_judgment(sheet_no):
        conn = get_db()
        with read_snapshot(conn):
            judgment = services.query_sheet(conn, sheet_no)
        return jsonify(
            {
                "ok": True,
                "sheet_no": judgment["sheet_no"],
                "total_tests": judgment["total_tests"],
                "alpha": judgment["alpha"],
                "available_count": judgment["available_count"],
                "missing_count": judgment["missing_count"],
                "first_failure_rank": judgment["first_failure_rank"],
                "segments": [v.to_dict() for v in judgment["segments"]],
                "index_reads": judgment["index_reads"],
            }
        )

    return app


def click_echo(message):
    # Imported lazily so the factory stays usable without the CLI present.
    import click

    click.echo(message)
