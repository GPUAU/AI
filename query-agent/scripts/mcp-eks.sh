#!/bin/sh
# 운영(EKS) Pod 안에 읽기 전용 MCP 서버를 하나 더 띄워 stdio로 붙는다(MCP Inspector·Claude Code용).
#   npx @modelcontextprotocol/inspector "$PWD/query-agent/scripts/mcp-eks.sh"   # 저장소 루트에서, 절대 경로로
# Inspector에 kubectl 명령을 직접 주면 '--'를 Inspector가 먹어 kubectl이 '-m'을 제 옵션으로 읽고 실패한다.
exec env KUBECONFIG="${KUBECONFIG_U13:-$HOME/.kube/u1-3.yaml}" \
  kubectl exec -i -n u1-3 deploy/query-agent -- python -m app.mcp_server --readonly
