"""基于 Python 标准库 ThreadingHTTPServer 的纺织机台选型 HTTP 接口服务。"""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import sqlite3
from typing import Any
from urllib.parse import urlparse

from textile_loom_select.coordinator import TextileSelectionCoordinator
from textile_loom_select.dye_vat_ingest.contracts import CraftIngestError
from textile_loom_select.loom_match_reduce.contracts import ReductionError
from textile_loom_select.mill_order_wal.contracts import (
    IdempotencyConflictError,
    OptimisticLockConflictError,
    WalStorageError,
)
from textile_loom_select.retention_guard.contracts import RetentionError
from textile_loom_select.warp_outlier_gate.contracts import StaleRuleEpochError
from textile_loom_select.weave_score_accum.contracts import AccumulationError

REGISTERED_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康状态与 WAL 账本元数据"},
    {"method": "GET", "path": "/routes", "summary": "列出全部已注册 HTTP 路由"},
    {"method": "POST", "path": "/api/v1/ingest-reduce", "summary": "提交工艺分片并执行选型归约排序"},
    {"method": "POST", "path": "/api/v1/retract-order", "summary": "撤销工单分片并重算排序榜单"},
    {"method": "POST", "path": "/api/v1/rules/rollback", "summary": "回滚选型规则版本并隔离历史累积"},
    {"method": "GET", "path": "/api/v1/probe/parity", "summary": "运行多工艺切分等价性与撤单校验"},
    {"method": "POST", "path": "/api/v1/retention/evaluate", "summary": "对载荷执行洪峰甄别与新机留用凭据评估"},
    {"method": "GET", "path": "/api/v1/retention/summary", "summary": "返回最近一次全量台账留用甄别摘要"},
)


class TextileHttpDispatcher:
    """无状态路由分发器，供 ThreadingHTTPServer 与单元测试直接调用。"""

    def __init__(self, coordinator: TextileSelectionCoordinator) -> None:
        self.coordinator = coordinator

    def dispatch(
        self,
        method: str,
        raw_path: str,
        body_bytes: bytes = b"",
    ) -> tuple[int, dict[str, Any]]:
        """解析路径与请求体并返回 (HTTP状态码, JSON字典)。"""
        parsed = urlparse(raw_path)
        path = parsed.path
        upper_method = method.upper()

        try:
            if upper_method == "GET" and path == "/healthz":
                return HTTPStatus.OK.value, self.coordinator.status()

            if upper_method == "GET" and path == "/routes":
                return HTTPStatus.OK.value, {"routes": list(REGISTERED_ROUTES)}

            if upper_method == "GET" and path == "/api/v1/probe/parity":
                return HTTPStatus.OK.value, self.coordinator.run_parity_probe(count=20)

            if upper_method == "GET" and path == "/api/v1/retention/summary":
                return HTTPStatus.OK.value, {
                    "retention": self.coordinator._retention_summary(),
                }

            if upper_method == "POST" and path == "/api/v1/retention/evaluate":
                payload = self._parse_json_body(body_bytes)
                records = payload.get("records")
                if not isinstance(records, list):
                    return HTTPStatus.BAD_REQUEST.value, {
                        "error": "invalid_payload",
                        "detail": "records 必须为列表",
                    }
                epoch = payload.get("rule_epoch")
                result = self.coordinator.evaluate_retention_payload(
                    records,
                    rule_epoch=int(epoch) if epoch is not None else None,
                )
                return HTTPStatus.OK.value, result

            if upper_method == "POST" and path == "/api/v1/ingest-reduce":
                payload = self._parse_json_body(body_bytes)
                shard_id = str(payload.get("shard_id", "")).strip()
                idempotency_key = str(payload.get("idempotency_key", "")).strip()
                records = payload.get("records")
                if not isinstance(records, list):
                    return HTTPStatus.BAD_REQUEST.value, {
                        "error": "invalid_payload",
                        "detail": "records 必须为列表",
                    }
                expected_rev = payload.get("expected_lock_rev")
                result = self.coordinator.submit_craft_shard(
                    shard_id=shard_id,
                    idempotency_key=idempotency_key,
                    raw_records=records,
                    expected_lock_rev=int(expected_rev) if expected_rev is not None else None,
                )
                return HTTPStatus.OK.value, result

            if upper_method == "POST" and path == "/api/v1/retract-order":
                payload = self._parse_json_body(body_bytes)
                order_id = str(payload.get("order_id", "")).strip()
                expected_rev = payload.get("expected_lock_rev")
                result = self.coordinator.retract_craft_order(
                    order_id=order_id,
                    expected_lock_rev=int(expected_rev) if expected_rev is not None else None,
                )
                return HTTPStatus.OK.value, result

            if upper_method == "POST" and path == "/api/v1/rules/rollback":
                payload = self._parse_json_body(body_bytes)
                if "target_epoch" not in payload:
                    return HTTPStatus.BAD_REQUEST.value, {
                        "error": "invalid_payload",
                        "detail": "缺少 target_epoch 参数",
                    }
                target_epoch = int(payload["target_epoch"])
                expected_rev = payload.get("expected_lock_rev")
                result = self.coordinator.rollback_rule_epoch(
                    target_epoch=target_epoch,
                    expected_lock_rev=int(expected_rev) if expected_rev is not None else None,
                )
                return HTTPStatus.OK.value, result

            return HTTPStatus.NOT_FOUND.value, {
                "error": "route_not_found",
                "method": upper_method,
                "path": path,
            }
        except (OptimisticLockConflictError, IdempotencyConflictError) as exc:
            return HTTPStatus.CONFLICT.value, {
                "error": type(exc).__name__,
                "detail": str(exc),
            }
        except (
            CraftIngestError,
            StaleRuleEpochError,
            ReductionError,
            AccumulationError,
            RetentionError,
            WalStorageError,
            sqlite3.Error,
            ValueError,
            TypeError,
            json.JSONDecodeError,
        ) as exc:
            return HTTPStatus.BAD_REQUEST.value, {
                "error": type(exc).__name__,
                "detail": str(exc),
            }

    @staticmethod
    def _parse_json_body(body_bytes: bytes) -> dict[str, Any]:
        if not body_bytes:
            return {}
        data = json.loads(body_bytes.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON 请求体顶层必须为对象")
        return data


def make_request_handler(dispatcher: TextileHttpDispatcher) -> type[BaseHTTPRequestHandler]:
    """构建绑定指定分发器的 ThreadingHTTPServer 请求处理器类。"""

    class _TextileApiHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            status, payload = dispatcher.dispatch(method, self.path, body)
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            # 保持测试与 CLI 服务输出安静整洁
            return None

    return _TextileApiHandler


def create_http_server(
    coordinator: TextileSelectionCoordinator,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """创建并绑定多线程标准库 HTTP 服务实例。"""
    dispatcher = TextileHttpDispatcher(coordinator)
    handler_cls = make_request_handler(dispatcher)
    return ThreadingHTTPServer((host, port), handler_cls)
