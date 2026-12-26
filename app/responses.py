"""Common feedback for dashboard forms enhanced with fetch."""
from flask import flash, jsonify, redirect, request, url_for


def action_response(anchor: str, message: str, status: int = 200):
    """Share form mutations between progressive enhancement and normal POSTs."""
    if request.headers.get("X-Requested-With") == "fetch":
        if status >= 400:
            return jsonify(ok=False, error=message), status
        return jsonify(ok=True, message=message)
    flash(message, "error" if status >= 400 else "success")
    return redirect(url_for("dashboard.dashboard", _anchor=anchor))
