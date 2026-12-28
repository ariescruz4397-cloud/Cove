// Compiled only into the test client. No server, credentials, host API or live model.
using System;
using System.IO;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
namespace CoveDesktop {
    internal partial class Shell {
        const string Fixture="https://192.168.77.17:8445";
        int documents, catalogCalls;
        bool catalogFail;
        const string Catalog = "{\"freeOnly\":true,\"models\":[{\"provider\":\"google\",\"model\":\"relay/gemini-3.5-flash-lite\",\"free\":true,\"ready\":true},{\"provider\":\"google\",\"model\":\"gemini-hidden\",\"free\":true,\"ready\":false},{\"provider\":\"google\",\"model\":\"gemini-premium\",\"free\":false,\"ready\":true},{\"provider\":\"cloudflare\",\"model\":\"fixture\",\"free\":true,\"ready\":true}]}";
        async Task<string> Panel(string expected) {
            for(int i=0;i<80;i++){
                var text=await core.ExecuteScriptAsync("document.querySelector('#cove-desktop-shared-quota')?.innerText || ''");
                if(text.Contains(expected))return text;
                await Task.Delay(100);
            }
            throw new Exception("Panel timeout: "+expected);
        }
        async Task QuotaFlow(string file){
            quotaTimer.Stop();
            var dir=Directory.CreateDirectory(Path.Combine(root,"QuotaBridge")).FullName;
            var snapshot=Path.Combine(dir,"snapshot.json");
            var raw=File.ReadAllText(file);
            File.WriteAllText(snapshot,raw);
            core.Navigate(Fixture+"/cove/quotas");
            await Until(()=>!loading && core.Source==Fixture+"/cove/quotas","wrong origin");
            Check(catalogCalls==0 && await core.ExecuteScriptAsync("!!document.querySelector('#cove-desktop-shared-quota')")=="false","wrong origin");
            server=QuotaData.Origin;Connect();
            await Until(()=>!loading && core!=null && core.DocumentTitle=="Synthetic sign in","fixture origin");
            Check(catalogCalls==0,"wrong path");
            core.Navigate(server+"/cove/quotas");
            await Until(()=>!loading && core.Source==server+"/cove/quotas","quotas");
            string result=await Panel("Gemini 3.5 Flash Lite");
            Check(!result.Contains("Hidden")&&!result.Contains("Premium")&&!result.Contains("secret"),"exact model gate");
            Check(result.Contains("1 / 15")&&result.Contains("neurons used")&&result.Contains("~")&&result.Contains("stale")&&result.Contains("Paused")&&result.Contains("previous UTC"),"readings and labels");
            Console.WriteLine("PASS WebView2 panel, exact origin/route/catalog, Google, Cloudflare, stale, reset and paused");
            catalogFail=true;PaintQuota();
            Check(!(await Panel("readings hidden")).Contains("Gemini"),"401 gate");
            catalogFail=false;
            var serializer=new System.Web.Script.Serialization.JavaScriptSerializer();
            var empty=serializer.Deserialize<System.Collections.Generic.Dictionary<string,object>>(raw);
            empty["accounts"]=new object[0];
            File.WriteAllText(snapshot,serializer.Serialize(empty));PaintQuota();
            Check(!(await Panel("No shared dashboard readings")).Contains("neurons used"),"empty mappings");
            File.Delete(snapshot);PaintQuota();await Panel("snapshots unavailable");
            File.WriteAllText(snapshot,raw);PaintQuota();await Panel("Gemini");
            var stale=System.Text.RegularExpressions.Regex.Replace(raw,@"(?<="":)\d{13}", "1000000000000");
            File.WriteAllText(snapshot,stale);PaintQuota();await Task.Delay(200);
            await Panel("snapshots unavailable");
            File.WriteAllText(snapshot,raw);PaintQuota();await Panel("Gemini");
            File.Delete(snapshot);PaintQuota();await Panel("snapshots unavailable");
            Console.WriteLine("PASS unauthorized, empty mappings, missing, expired, restored and removed snapshot");
        }
        static void Check(bool condition, string name) {
            if(!condition)throw new Exception(name);
        }
        void SetupTest() {
            root=Path.Combine(Path.GetTempPath(),"CoveTest-"+Guid.NewGuid().ToString("N"));
            Check(Policy.Load(root)==Policy.Default,"default");
            foreach(var value in new[]{"http://192.168.1.1","https://example.com","https://192.168.1.1.evil.invalid",
                "https://8.8.8.8","https://127.0.0.1","https://169.254.169.254","https://192.168.01.5",
                "https://user@192.168.1.1","https://10.0.0.1:0","https://10.0.0.1:65536","https://10.1.0.1/path",
                "https://172.32.0.1","https://10.0.0.1?key=x","https://10.0.0.1#frag","file:///etc"})
                Check(Policy.Server(value)==null,"reject "+value);
            foreach(var value in new[]{Fixture,Policy.Default,"https://10.0.0.1","https://172.16.0.1","https://172.31.0.1"})
                Check(Policy.Server(value+"/")==value,"accept "+value);
            Check(Policy.Local(Fixture,Fixture+"/auth") && !Policy.Local(Fixture,"https://192.168.77.17:8444/") &&
                !Policy.Local(Fixture,"https://foo@192.168.77.17:8445/") &&
                Policy.Local(Fixture,"wss://192.168.77.17:8445/ws",true),"origin");
            Check(Policy.External(Fixture,"https://example.org/guide") && !Policy.External(Fixture,"file:///etc") &&
                !Policy.External(Fixture,"javascript:void(0)") && !Policy.External(Fixture,"https://fake@site.invalid/") &&
                !Policy.External(Fixture,"https://example.org/managed-app/abc"),"external");
            Check(Policy.Profile(root,Fixture)!=Policy.Profile(root,Policy.Default),"profile isolation");
            Policy.Save(root,Fixture);
            File.WriteAllText(Path.Combine(root,"server.txt"),"http://example.invalid");
            Check(Policy.Load(root)==null,"corrupt preferences");
            Policy.Save(root,Fixture);
            Check(Policy.Load(root)==Fixture,"persist");
            Console.WriteLine("PASS origin, port, transport, external links, settings and profile separation");
            Shown+=async delegate{
                try {
                    await Until(()=>failed,"first response");
                    Check(detail.Text.Contains("503") && retry.Visible,"offline message: "+detail.Text);
                    retry.PerformClick();
                    await Until(()=>!loading && !failed && core!=null && core.DocumentTitle=="Synthetic sign in","retry");
                    Check(server==Fixture && documents==2 && view.Visible && !screen.Visible,"ready");
                    Check(!core.Settings.AreDevToolsEnabled && !core.Settings.AreHostObjectsAllowed &&
                          !core.Settings.IsWebMessageEnabled && !core.Profile.IsPasswordAutosaveEnabled &&
                          !core.Profile.IsGeneralAutofillEnabled,"privileges");
                    Console.WriteLine("PASS real WebView2 HTTP 503, retry to fixture, profile and IPC controls");
                    core.Navigate(Fixture+"/code");
                    await Until(()=>core.DocumentTitle=="Synthetic Code" && back.Enabled,"code");
                    back.PerformClick();
                    await Until(()=>core.DocumentTitle=="Synthetic sign in" && forward.Enabled,"back");
                    forward.PerformClick();
                    await Until(()=>core.DocumentTitle=="Synthetic Code","forward");
                    home.PerformClick();
                    await Until(()=>core.DocumentTitle=="Synthetic sign in" && !loading,"home");
                    bool denied=false;
                    core.NavigationStarting+=(o,e)=>{if(e.Uri.StartsWith("https://other.invalid/"))denied=e.Cancel;};
                    core.Navigate("https://other.invalid/");
                    await Until(()=>denied,"blocked");
                    Check(Policy.Local(server,core.Source),"nonlocal navigation");
                    Console.WriteLine("PASS same-origin Code path, back, forward, home and blocked foreign navigation");
                    var file=Environment.GetEnvironmentVariable("COVE_QUOTA_QA_FIXTURE");
                    if(!String.IsNullOrEmpty(file))await QuotaFlow(file);
                    await LocalFlow();
                } catch(Exception ex) {
                    Console.WriteLine("FAIL "+ex.Message+" "+detail.Text);
                    Environment.ExitCode=1;
                } finally {Close();}
            };
        }
        async Task Until(Func<bool> predicate,string reason) {
            for(int i=0;i<140;i++){if(predicate())return;await Task.Delay(100);}
            throw new Exception("Timeout "+reason);
        }
        void TestNetwork(CoreWebView2Environment env) {
            core.WebResourceRequested+=(o,e)=>{
                if(e.Response!=null)return;
                if(e.Request.Uri==QuotaData.Origin+"/api/v1/cove/routing" && e.Request.Method=="GET"){
                    catalogCalls++;
                    e.Response=env.CreateWebResourceResponse(new MemoryStream(Encoding.UTF8.GetBytes(Catalog)),catalogFail?401:200,"Fixture","Content-Type: application/json\r\nCache-Control: no-store");return;
                }
                if(!Policy.Local(server,e.Request.Uri) || e.ResourceContext!=CoreWebView2WebResourceContext.Document){
                    e.Response=env.CreateWebResourceResponse(null,403,"Blocked","");return;
                }
                int status=(++documents==1)?503:200;
                string title=e.Request.Uri.EndsWith("/code")?"Synthetic Code":"Synthetic sign in";
                string html="<!doctype html><title>"+title+"</title><main id='cove-main' aria-label='Quotas'><div id='cove-quota-companion-slot'></div>"+title+"</main>";
                if(e.Request.Uri.Contains("?coveEngine="))html="<!doctype html><title>Local fixture</title><div class='desktop-workspace'><div class='composer-card'><textarea aria-label='Code request'></textarea><button class='send-btn' onclick='window.sent=true'>Send</button></div></div>";
                e.Response=env.CreateWebResourceResponse(new MemoryStream(Encoding.UTF8.GetBytes(html)),status,status==200?"OK":"Offline","Content-Type: text/html\r\nCache-Control: no-store");
            };
        }
    }
}
