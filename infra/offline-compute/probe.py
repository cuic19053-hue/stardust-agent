"""End-to-end synthetic inputs. No users, model requests or ledger entries."""
import base64
import json
import socket
import struct

def invoke(operation, body, expected=200, *, data=None):
    packet = json.dumps({"op":operation, "body":body}, ensure_ascii=False).encode()
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(20)
        conn.connect("/run/stardust-offline/compute.sock")
        conn.sendall(struct.pack("!I", len(packet)) + packet)
        if data is not None:
            for offset in range(0, len(data), 65536):
                chunk = data[offset:offset+65536]
                conn.sendall(struct.pack("!I", len(chunk)) + chunk)
            conn.sendall(struct.pack("!I", 0))
        with conn.makefile("rb") as stream:
            status, length = struct.unpack("!II", stream.read(8))
            if status != expected or length > 16*1024*1024:
                raise RuntimeError((operation, status, length))
            return json.loads(stream.read(length))


def main():
    content = base64.b64encode("标题\n\n实验记录".encode()).decode()
    doc = invoke("document-extract", {"original_name":"source.txt", "kind":"source", "content_base64":content})
    assert "[行 3] 实验记录" in doc["text"]
    chunks = invoke("document-index", {"project_id":"a"*32,"text":doc["text"]})
    assert chunks["chunks"] and chunks["index_mode"] == "keyword_fallback"
    assert invoke("figure-specs", {"items":[]}) == []
    diagram = invoke("project-render-diagram", {"nodes":["校验","上线"]})
    assert base64.b64decode(diagram["png"]).startswith(b"\x89PNG")
    project = {"id":"a"*32, "state":{"skill_id":"innovation-research","budget":"1000元"},
               "sections":{"budget":"总预算为1000元。"}, "outline":[{"id":"budget","title":"项目预算"}]}
    assert invoke("project-recommend-outline", {"project":project})["outline"]
    project["state"]["_pending_fact_update"] = {
        "id":"candidate", "quote":"总预算改为2000元", "changes":{"budget":"2000元"}, "prior":{"budget":"1000元"}}
    plan = invoke("project-preview-fact-update", {"project":project})["plan"]
    assert "2000元" in invoke("project-check-fact-update", {"project":project, "token":plan["token"]})["fields"]["sections"]["budget"]
    invoke("project-check-amendment", {"project":project,"documents":[],"selection":{
        "previous_document_id":"previous","current_document_id":"current",
        "selected_ids":["a"],"snapshot":"0"*64,"revision":2}},409)
    invoke("project-check-intake", {},404)
    invoke("billing-redeem", {},404)
    invoke("document-index", {"project_id":"a"*32,"text":"example","allow_private_embeddings":True},422)
    stream = invoke("document-stream", {"original_name":"large.md", "kind":"source"},
                    data="标题\n\n保留位置".encode() + b" " * (1024*1024+1))
    assert "[行 3] 保留位置" in stream["text"]
    invoke("document-stream", {"original_name":"test.txt", "kind":"source", "storage_path":"unexpected"}, 400)
    print("Eight local operations, streamed extraction over 1 MiB and four boundary checks passed")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions required")
    main()
