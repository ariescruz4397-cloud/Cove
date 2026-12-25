import os
import http.client,json,ssl,time,re,html
from pathlib import Path
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
ROOT = Path(os.environ.get("COVE_FREE_CLOUD_CREDENTIAL_DIR", "/etc/cove/free-cloud"))
G={"gemini-helium","gemini-4-hydrogen","gemini-3.5-flash-lite","gemini-3-flash-preview","gemini-3.1-flash-lite"}
C={"@cf/google/gemma-4-26b-a4b-it","@cf/qwen/qwen3.8-27b","@cf/zai-org/glm-4.7-flash","@cf/openai/gpt-oss-20b","@cf/openai/gpt-oss-120b"}
CF_ACCOUNT=(ROOT/"cloudflare-account").read_text().strip()
assert re.fullmatch("[a-f0-9]{32}",CF_ACCOUNT)
FIELDS={"model","messages","stream","stream_options","max_tokens","max_completion_tokens","temperature","top_p","frequency_penalty","presence_penalty","stop","seed","tools","tool_choice","parallel_tool_calls","response_format","reasoning_effort"}
def normalize_google_effort(model,payload):
 # Hydrogen requires at least LOW thinking. FCC's global OFF policy emits
 # none, which Google's compatibility endpoint maps to unsupported MINIMAL.
 # The exact-model free-tier, credentials and tool checks still run first.
 if model=="gemini-4-hydrogen" and payload.get("reasoning_effort") in ("none","minimal"):
  payload["reasoning_effort"]="low"
cache=None; until=0
def c(host):return http.client.HTTPSConnection(host,443,timeout=120,context=ssl.create_default_context())
def google_catalog():
 global cache,until
 if cache is not None and time.monotonic()<until:return cache
 cc=c("aistudio.google.com")
 try:
  cc.request("GET","/docs/pricing",headers={"Accept":"text/markdown"});r=cc.getresponse()
  if r.status!=200 or not r.getheader("content-type","").startswith("text/markdown"):raise ValueError("catalog unavailable")
  s=r.read(2*1024*1024).decode()
 finally:cc.close()
 allowed=set()
 for name in G:
  m=re.search(r"(?m)^## [^\n]*\{#"+re.escape(name)+r"\}[^\n]*\n(.*?)(?=^## |\Z)",s,re.S|re.M)
  if not m:continue
  found=set()
  for row in re.findall(r"<tr>(.*?)</tr>",m.group(1),re.S):
   cells=[html.unescape(re.sub(r"<[^>]+>"," ",v)).strip() for v in re.findall(r"<(?:td|th)[^>]*>(.*?)</(?:td|th)>",row,re.S)]
   if len(cells)>=3 and cells[1]=="Free of charge":
    if cells[0].startswith("Input price"):found.add("input")
    if cells[0].startswith("Output price"):found.add("output")
  if found=={"input","output"}:allowed.add(name)
 cache=allowed;until=time.monotonic()+120
 return allowed
class H(BaseHTTPRequestHandler):
 protocol_version="HTTP/1.0"
 def log_message(self,*a):pass
 def reply(self,status,x):
  b=json.dumps(x).encode();self.send_response(status);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)
 def err(self,status,message): self.reply(status,{"error":{"message":message,"type":"free_only_relay"}})
 def provider(self,suffix):
  for p in ("google","cloudflare"):
   if self.path=="/"+p+"/v1/"+suffix:return p
  return None
 def do_GET(self):
  p=self.provider("models")
  if not p:return self.err(404,"Not found")
  try:
   models=google_catalog() if p=="google" else C
   return self.reply(200,{"object":"list","data":[{"id":m,"object":"model","owned_by":p} for m in sorted(models)]})
  except Exception:return self.err(503,"Free model catalog unavailable")
 def do_POST(self):
  p=self.provider("chat/completions")
  if not p:return self.err(404,"Not found")
  try:
   n=int(self.headers.get("Content-Length","0"))
   if not 0<n<=5*1024*1024:return self.err(400,"Invalid request size")
   x=json.loads(self.rfile.read(n));model=x.get("model","")
   if model not in (G if p=="google" else C):return self.err(403,"Only approved free-tier models allowed")
   if any(x.get(k) for k in ("plugins","models","provider","route","transforms","extra_body","web_search_options")):return self.err(403,"Paid add-ons and routing overrides prohibited")
   if any(t.get("type")!="function" for t in x.get("tools",[])):return self.err(403,"Only client-side function tools permitted")
   if not (ROOT/(p+"-free-approved")).is_file():return self.err(403,"Free plan confirmation required")
   auth=self.headers.get("Authorization","")
   if not auth.startswith("Bearer ") or len(auth)<20 or len(auth)>512:return self.err(401,"Provider key required")
   if p=="google" and model not in google_catalog():return self.err(403,"Exact Gemini model not currently verified free")
   payload={k:v for k,v in x.items() if k in FIELDS}
   if p=="google":
    host,path="generativelanguage.googleapis.com","/v1beta/openai/chat/completions"
    payload.pop("seed",None);payload.pop("parallel_tool_calls",None)
    normalize_google_effort(model,payload)
    # Preserve only ordinary chat fields; no hosted search, cache, batch, or paid service tier.
   else:
    host,path="api.cloudflare.com","/client/v4/accounts/"+CF_ACCOUNT+"/ai/v1/chat/completions"
    payload.pop("stream_options",None);payload.pop("parallel_tool_calls",None)
   cc=c(host)
   try:
    cc.request("POST",path,json.dumps(payload).encode(),{"Authorization":auth,"Content-Type":"application/json","Accept":"text/event-stream" if payload.get("stream") else "application/json"})
    r=cc.getresponse();self.send_response(r.status);self.send_header("Content-Type",r.getheader("Content-Type","application/json"));self.end_headers()
    while True:
     chunk=r.read1(16384)
     if not chunk:break
     self.wfile.write(chunk);self.wfile.flush()
   finally:cc.close()
  except (BrokenPipeError,ConnectionResetError):pass
  except Exception:
   try:self.err(502,"Free-tier upstream unavailable")
   except Exception:pass
ThreadingHTTPServer(("127.0.0.1",18083),H).serve_forever()
