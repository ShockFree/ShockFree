"""Sinh values cho hai release tách namespace từ chart opentelemetry-demo.

- obs-values.yaml: release ở namespace observability, tắt mọi component của ứng dụng,
  giữ collector, Jaeger, Prometheus, Grafana, OpenSearch.
- demo-values.yaml: release ở namespace demo, tắt phần observability,
  trỏ OTEL_COLLECTOR_NAME sang collector ở namespace observability.

Cần PyYAML: pip install pyyaml
"""
import os
import sys

import yaml

# Windows: console mặc định cp1252, không in được tiếng Việt
sys.stdout.reconfigure(encoding="utf-8")

COLLECTOR_FQDN = "otel-collector.observability.svc.cluster.local"
OBS_PARTS = ["opentelemetry-collector", "jaeger", "prometheus", "grafana", "opensearch"]

# Đối số 2 (tuỳ chọn): thư mục ghi obs-values.yaml và demo-values.yaml
OUT = sys.argv[2] if len(sys.argv) > 2 else "."
chart = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
components = chart.get("components") or {}

obs = {"components": {name: {"enabled": False} for name in components}}

# Collector nằm ở observability nhưng một số receiver/extension gọi service của demo bằng
# tên ngắn; trỏ sang tên đầy đủ ở namespace demo.
DEMO = "demo.svc.cluster.local"
collector_cfg = {
    "receivers": {
        "kafkametrics": {"brokers": [f"kafka.{DEMO}:9092"]},
        "prometheus/ad": {"config": {"scrape_configs": [{
            "job_name": "ad", "scrape_interval": "10s",
            "static_configs": [{"targets": [f"ad.{DEMO}:9465"]}]}]}},
        "postgresql/events": {"endpoint": f"astronomy-db.{DEMO}:5432"},
    },
    "extensions": {"opamp": {"server": {"ws": {"endpoint": f"ws://opamp-server.{DEMO}:4320/v1/opamp"}}}},
}

# OBS_LIGHT=1 (mặc định): tắt OpenSearch và Grafana để vừa máy ảo Docker 6 GB.
# Oracle chỉ cần collector, Jaeger (trace) và Prometheus (metric); pipeline logs chỉ ra debug.
if os.environ.get("OBS_LIGHT", "1") == "1":
    obs["opensearch"] = {"enabled": False}
    obs["grafana"] = {"enabled": False}
    collector_cfg["service"] = {"pipelines": {"logs": {"exporters": ["debug"]}}}
obs["opentelemetry-collector"] = {"config": collector_cfg}

demo = {part: {"enabled": False} for part in OBS_PARTS}
# Chart mặc định đặt OTEL_COLLECTOR_NAME=otel-collector, là tên ngắn chỉ phân giải
# được trong cùng namespace. Các service dùng biến này cho endpoint OTLP
# (http://$(OTEL_COLLECTOR_NAME):4318) nên phải ghi đè bằng tên đầy đủ.
demo["default"] = {"envOverrides": [{"name": "OTEL_COLLECTOR_NAME", "value": COLLECTOR_FQDN}]}
# frontend-proxy (Envoy) định tuyến /jaeger/ui và /grafana tới tên ngắn "jaeger", "grafana";
# sau khi tách namespace phải trỏ sang tên đầy đủ ở observability.
demo["components"] = {"frontend-proxy": {"envOverrides": [
    {"name": "JAEGER_HOST", "value": "jaeger.observability.svc.cluster.local"},
    {"name": "GRAFANA_HOST", "value": "grafana.observability.svc.cluster.local"},
]}}

# Chart đặt request = limit cho mọi component (tổng ~8,4 GB request), vượt RAM của node kind
# trên máy ảo Docker 6 GB nên scheduler từ chối pod. RAM thực dùng thấp hơn nhiều (~3,6 GB).
# REQ_RATIO (mặc định 0.5): request = limit × hệ số, giữ nguyên limit (QoS Burstable).
# DISABLE_AI=1 (mặc định): tắt agent, chatbot, mcp; bước Chuẩn bị không cần chúng.
ratio = float(os.environ.get("REQ_RATIO", "0.5"))
disable_ai = os.environ.get("DISABLE_AI", "1") == "1"
for name, comp in components.items():
    if disable_ai and name in ("agent", "chatbot", "mcp"):
        demo["components"].setdefault(name, {})["enabled"] = False
        continue
    lim = (((comp or {}).get("resources") or {}).get("limits") or {}).get("memory")
    if lim and ratio < 1:
        num = int("".join(ch for ch in lim if ch.isdigit())); unit = lim.lstrip("0123456789")
        demo["components"].setdefault(name, {})["resources"] = {
            "limits": {"memory": lim}, "requests": {"memory": f"{max(1, int(num * ratio))}{unit}"}}

yaml.safe_dump(obs, open(os.path.join(OUT, "obs-values.yaml"), "w", encoding="utf-8"), sort_keys=False)
yaml.safe_dump(demo, open(os.path.join(OUT, "demo-values.yaml"), "w", encoding="utf-8"), sort_keys=False)
print(f"{len(components)} component bị tắt trong obs-values.yaml; đã ghi demo-values.yaml")
