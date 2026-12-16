import json,os,re,threading,time,urllib.request,urllib.error,botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
R=os.environ.get("AWS_REGION","us-east-1");EP="https://management.%s.kiro.dev/"%R
S=re.compile(r"(?m)^settings\s*:\s*(#.*)?$")
AGAIN=("ThrottlingException","InternalServerException","ServiceUnavailable","ServiceUnavailableException")
class Conflict(Exception):pass
def kind(t):
 m=re.search(r'"__type"\s*:\s*"(?:[^"#]*#)?([A-Za-z]+)',t);n=m.group(1) if m else ""
 return n or next((x for x in AGAIN+("ResourceNotFoundException","ConflictException","AccessDeniedException","ValidationException") if x in t),"")
def em(op,**b):
 d=json.dumps(b).encode();err=""
 for i in range(7):
  c=botocore.session.get_session().get_credentials().get_frozen_credentials()
  q=AWSRequest("POST",EP,data=d,headers={"Content-Type":"application/x-amz-json-1.0","X-Amz-Target":"KiroControlPlaneQDeveloperService."+op})
  SigV4Auth(c,"q",R).add_auth(q)
  try:return json.loads(urllib.request.urlopen(urllib.request.Request(EP,data=d,headers=dict(q.headers),method="POST"),timeout=30).read() or b"{}")
  except urllib.error.HTTPError as e:
   t=e.read().decode("utf-8","replace")[:400];k=kind(t)
   if k=="ResourceNotFoundException":return None
   if k=="ConflictException":raise Conflict("%s: %s"%(op,t))
   if k=="AccessDeniedException":raise Exception("%s denied. The role needs q:%s. %s"%(op,op,t))
   if k not in AGAIN and e.code<500 and e.code!=429:raise Exception("%s HTTP %s: %s"%(op,e.code,t))
   err="HTTP %s %s"%(e.code,t)
  except Exception as e:err=type(e).__name__+" "+str(e)[:200]
  print("retry",op,err);time.sleep(min(2**i,30))
 raise Exception("%s failed after retries: %s"%(op,err))
def uq(v):
 v=v.split(" #")[0].strip();return v[1:-1] if len(v)>1 and v[0]==v[-1] and v[0] in "\"'" else v
def merge(t,kv):
 L=t.splitlines();i=next((n for n,l in enumerate(L) if S.match(l)),None)
 if i is None:
  if any(l.startswith("settings") for l in L):raise Exception("inline settings: edit the policy by hand")
  L+=["","settings:"];i=len(L)-1
 e=next((n for n in range(i+1,len(L)) if L[n] and L[n][0] not in " \t#"),len(L))
 m=next((re.match(r"\s+",L[n]).group() for n in range(i+1,e) if re.match(r"\s+\S+\s*:",L[n])),"  ")
 j=max([n for n in range(i+1,e) if L[n].strip()]+[i])+1
 for k,v in kv.items():
  h=next((n for n in range(i+1,e) if re.match(r"\s+"+re.escape(k)+r"\s*:",L[n])),None)
  if h is None:L.insert(j,m+k+": "+v);j+=1;e+=1
  elif uq(L[h].split(":",1)[1])!=uq(v):L[h]=m+k+": "+v
 return "\n".join(L)+"\n"
def listall():
 rs,t=[],None
 while True:
  a=em("ListEnterpriseManagementResources",**({"nextToken":t} if t else {})) or {};rs+=a.get("resources",[]);t=a.get("nextToken")
  if not t:return rs
def choose(rs,profile=""):
 h=[r for r in rs if any(s.get("scopeType")=="PROFILE" and profile in ("",s.get("scopeId")) for s in r.get("associatedScopes",[]))]
 if len(h)==1:return h[0]["resourceId"]
 if not h:raise Exception("No Controls policy is assigned to %s. Create and assign one in the Kiro console (Controls), "
  "then deploy again, or set ConfigureKiroPolicy=false and add the KglSettings output by hand. Policies found: %s"
  %("profile "+profile if profile else "a Kiro profile in "+R,[(r["resourceId"],r.get("name")) for r in rs]))
 raise Exception("%d policies are assigned to profiles; set KiroPolicyId or KiroProfileId. Found: %s"%(len(h),[(r["resourceId"],r.get("name")) for r in h]))
def pick(p):return p.get("PolicyId") or choose(listall(),p.get("ProfileId",""))
def apply1(p,kv,publish,guard):
 rid=pick(p);dr=em("GetEnterpriseManagementResource",resourceId=rid,revision="DRAFT")
 dirty=bool(dr and dr.get("updatedAt"))
 if dirty and p.get("AllowExistingDraft")!="true":raise Exception("policy %s has unpublished draft changes; publish or discard them, or set AllowExistingDraft=true"%rid)
 rev="DRAFT" if dirty else "ENFORCING";path,base=None,""
 for f in (em("ListEnterpriseManagementResourceFiles",resourceId=rid,revision=rev) or {}).get("files",[]):
  if f.get("type")!="kgl":continue
  c=em("GetEnterpriseManagementResourceFile",resourceId=rid,type="kgl",path=f["path"],revision=rev)["content"]
  if path is None or S.search(c):path,base=f["path"],c
  if S.search(c):break
 if guard and not guard(base):return rid,"not ours"
 new=merge(base,kv)
 if new.rstrip("\n")==base.rstrip("\n"):return rid,"unchanged"
 a={"resourceId":rid,"files":[{"path":path or "policy.yaml","type":"kgl","content":new}]}
 if dr:a["ifMatch"]=dr["eTag"]
 et=em("PutEnterpriseManagementResourceFiles",**a)["eTag"];x={}
 if p.get("IdentityStoreId"):x["idcConfig"]={"identityStoreId":p["IdentityStoreId"],"region":R,"profileArn":p["ProfileArn"]}
 def drop():  # discard the draft this function opened, so a failed run leaves the policy as it found it
  if not dirty:
   try:em("DeleteEnterpriseManagementResourceDraft",resourceId=rid,ifMatch=et)
   except Exception as e:print("could not discard the draft:",e)
 try:
  v=em("ValidateEnterpriseManagementResource",target={"byResource":rid},**x)
  if not v.get("isValid") or not publish:
   drop()
   if not v.get("isValid"):raise Exception("validate failed: "+json.dumps(v.get("diagnostics",[])[:3]))
   return rid,"validated"
  return rid,str(em("PublishEnterpriseManagementResource",resourceId=rid,ifMatch=et,**x)["revision"])
 except Conflict:raise
 except Exception:
  drop();raise
def apply(p,kv,publish=True,guard=None):
 for i in range(4):
  try:return apply1(p,kv,publish,guard)
  except Conflict as e:
   if i==3:raise Exception("the policy kept changing while it was being updated: %s"%e)
   print("conflict, reading the policy again:",e);time.sleep(3*(i+1))
def ready(arns,left):  # wait until the first rotation has put a real key into both secrets
 s=botocore.session.get_session().create_client("secretsmanager",region_name=R)
 while True:
  if all(s.describe_secret(SecretId=a).get("LastRotatedDate") for a in arns):return
  if left()<90:raise Exception("the secrets were not rotated in time; check the KeyFunction logs")
  time.sleep(5)
ON=lambda E,M:{"user_activity_report.enabled":"true","user_activity_report.otel_export":"true","user_activity_report.otel_secret_arn":'"%s"'%M,"user_activity_report.otel_protocol":"http/protobuf","user_activity_report.otel_temporality":"delta","realtime_event_export.enabled":"true","realtime_event_export.secret_arn":'"%s"'%E}
OFF={"user_activity_report.otel_export":"false","realtime_event_export.enabled":"false"}
def work(action,p,left):
 E,M=p["EventsSecretArn"],p["MetricsSecretArn"]
 if action=="delete":
  if p.get("OnDelete")=="disable":
   try:print(apply(p,OFF,guard=lambda t:E in t or M in t))
   except Exception as e:print("delete: left the policy as is:",e)
  return {}
 ready([E,M],left);rid,r=apply(p,ON(E,M));print(rid,r);return {"PolicyId":rid,"Result":r}
def send(ev,cx,st,pid,data,why=""):
 b=json.dumps({"Status":st,"PhysicalResourceId":pid,"Data":data,"Reason":(why or cx.log_stream_name)[:500],"StackId":ev["StackId"],"RequestId":ev["RequestId"],"LogicalResourceId":ev["LogicalResourceId"]}).encode()
 for i in range(5):
  try:return urllib.request.urlopen(urllib.request.Request(ev["ResponseURL"],data=b,method="PUT",headers={"Content-Type":""}),timeout=30)
  except Exception as e:print("response not sent, retrying:",e);time.sleep(2**i)
def handler(ev,cx):
 left=lambda:cx.get_remaining_time_in_millis()/1000.0
 if "tf" in ev:return work(ev["tf"]["action"],ev,left)
 p=ev["ResourceProperties"];pid=ev.get("PhysicalResourceId","none");done=threading.Event()
 def late():
  if not done.is_set():done.set();send(ev,cx,"FAILED",pid,{},"timed out; see "+cx.log_stream_name)
 t=threading.Timer(max(left()-10,1),late);t.daemon=True;t.start()
 try:d=work(ev["RequestType"].lower(),p,left);st,msg,rid="SUCCESS","",d.get("PolicyId",pid)
 except Exception as e:print(e);st,msg,d,rid="FAILED",str(e),{},pid
 t.cancel()
 if not done.is_set():done.set();send(ev,cx,st,rid,d,msg)
