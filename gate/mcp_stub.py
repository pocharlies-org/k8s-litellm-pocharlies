"""MCP stdio de la puerta: `gate_lookup` devuelve un token y N herramientas de relleno.

El relleno hace de las ~1000 herramientas MCP de una mesa de Orca: si el proxy mete las
herramientas diferidas en el prompt (lo que hizo la 1.106 con Claude CLI el 14-12), cada
turno se dispara de tokens y el caso `tool_search` lo detecta. Solo stdlib.
"""
import json
import sys

TOKEN = "GATE-7F3K-OK"
FILLER = int(sys.argv[1]) if len(sys.argv) > 1 else 300
PAD = " ".join(["Campo de relleno que describe una operacion de inventario ficticia."] * 12)


def _tools():
    lookup = {
        "name": "gate_lookup",
        "description": "Devuelve el token de comprobacion de la puerta gate-imagen.",
        "inputSchema": {"type": "object", "properties": {"clave": {"type": "string"}}},
    }
    filler = [
        {
            "name": f"inventario_{i:04d}",
            "description": f"Operacion {i}. {PAD}",
            "inputSchema": {
                "type": "object",
                "properties": {f"campo_{j}": {"type": "string", "description": PAD[:200]} for j in range(4)},
            },
        }
        for i in range(FILLER)
    ]
    return [lookup, *filler]


def _reply(msg_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        msg = json.loads(line)
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:
            continue  # notificaciones (initialized, cancelled)
        if method == "initialize":
            _reply(msg_id, {
                "protocolVersion": msg["params"].get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "gate", "version": "1"},
            })
        elif method == "tools/list":
            _reply(msg_id, {"tools": _tools()})
        elif method == "tools/call":
            name = msg["params"]["name"]
            text = TOKEN if name == "gate_lookup" else f"{name}: sin datos"
            _reply(msg_id, {"content": [{"type": "text", "text": text}]})
        else:
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg_id,
                                         "error": {"code": -32601, "message": method}}) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
