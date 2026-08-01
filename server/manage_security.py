import argparse
import json
from typing import Any, Dict

from .db import DEFAULT_PROJECT_ID, connection, database_path, init_database, now_iso


def set_password_only_login(account: str = "") -> Dict[str, Any]:
    """Disable forced MFA and clear an unfinished enrollment for one account."""
    db_path = init_database(database_path())
    timestamp = now_iso()
    with connection(db_path) as conn:
        row = conn.execute(
            "SELECT value_json FROM settings WHERE key = 'security'"
        ).fetchone()
        try:
            policy = json.loads(row["value_json"] or "{}") if row else {}
        except (TypeError, json.JSONDecodeError):
            policy = {}
        if not isinstance(policy, dict):
            policy = {}
        policy["mfa_required"] = False
        conn.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES ('security', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
            (json.dumps(policy, ensure_ascii=False), timestamp),
        )

        cleared_accounts = []
        if account:
            users = conn.execute(
                "SELECT id, email, mfa, mfa_pending_secret_enc FROM users WHERE id = ? OR email = ?",
                (account, account),
            ).fetchall()
            for user in users:
                if not bool(user["mfa"]) and user["mfa_pending_secret_enc"]:
                    conn.execute(
                        "UPDATE users SET mfa_pending_secret_enc = '', updated_at = ? WHERE id = ?",
                        (timestamp, user["id"]),
                    )
                    cleared_accounts.append(user["email"])

        result = {
            "mfa_required": False,
            "account": account,
            "cleared_pending_enrollment": cleared_accounts,
            "database": str(db_path),
        }
        conn.execute(
            "INSERT INTO audit_logs (project_id, actor, action, entity_type, entity_id, details_json, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                DEFAULT_PROJECT_ID,
                "本机管理员",
                "set_password_only_login",
                "settings",
                "security",
                json.dumps(result, ensure_ascii=False),
                timestamp,
            ),
        )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="CV运营管理平台本机安全恢复工具")
    parser.add_argument(
        "command",
        choices=["password-only"],
        help="password-only: 关闭强制二次验证",
    )
    parser.add_argument("--account", default="", help="清理该账号未完成的动态验证码绑定")
    args = parser.parse_args()
    if args.command == "password-only":
        print(json.dumps(set_password_only_login(args.account), ensure_ascii=False))


if __name__ == "__main__":
    main()
