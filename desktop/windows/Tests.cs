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
        int documents;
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
                if(!Policy.Local(Fixture,e.Request.Uri) || e.ResourceContext!=CoreWebView2WebResourceContext.Document){
                    e.Response=env.CreateWebResourceResponse(null,403,"Blocked","");return;
                }
                int status=(++documents==1)?503:200;
                string title=e.Request.Uri.EndsWith("/code")?"Synthetic Code":"Synthetic sign in";
                string html="<!doctype html><title>"+title+"</title><main>"+title+"</main>";
                e.Response=env.CreateWebResourceResponse(new MemoryStream(Encoding.UTF8.GetBytes(html)),status,status==200?"OK":"Offline","Content-Type: text/html\r\nCache-Control: no-store");
            };
        }
    }
}
