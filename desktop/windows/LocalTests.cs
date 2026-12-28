using System;
using System.Text;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using System.Runtime.InteropServices;

namespace CoveDesktop {
    internal partial class Shell {
        string qaPick,qaNote;
        bool qaApprove,qaCancel;
        int qaReviews,qaDone;
        [DllImport("kernel32.dll",CharSet=CharSet.Unicode)]static extern bool CreateHardLink(string file,string source,IntPtr attr);
        static void MustReject(Action action,string why){
            try{action();}catch{return;}
            throw new Exception("Accepted "+why);
        }
        async Task LocalRequest(string words,bool approve,string expect,int reviews){
            int count=qaDone,shown=qaReviews;
            qaNote="";qaApprove=approve;
            await core.ExecuteScriptAsync("document.querySelector('textarea').value="+new System.Web.Script.Serialization.JavaScriptSerializer().Serialize(words));
            here.PerformClick();
            await Until(()=>qaDone>count,"native request "+words);
            Check(qaReviews==shown+reviews&&qaNote.Contains(expect),"review for "+words+" "+qaNote);
            Check(await core.ExecuteScriptAsync("!!window.sent")=="false","no server submission");
        }
        async Task LocalFlow(){
            string area=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Temp","Cove-Sample-"+Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(area);qaPick=area;
            string file=Path.Combine(area,"index.html");
            const string good="<!doctype html><title>Fixture</title><body><h1 onclick='alert(1)'>Bluebird</h1><script>window.secret=1</script><img src='https://other.invalid/'></body>\r\n";
            File.WriteAllText(file,good);
            try{
                using(var locked=new LocalProject(area,LocalOp.Source,7)){
                    Check(locked.Review.Contains(file),"scope");
                    MustReject(()=>File.WriteAllText(file,"changed"),"writer during review");
                    locked.Consume(LocalOp.Source,7,locked.Review);
                    MustReject(()=>locked.Consume(LocalOp.Source,7,locked.Review),"replay");
                }
                using(var a=new LocalProject(area,LocalOp.Check,2))MustReject(()=>a.Consume(LocalOp.Check,3,a.Review),"stale navigation");
                using(var a=new LocalProject(area,LocalOp.Check,2)){
                    a.ExpireForTest();
                    MustReject(()=>a.Consume(LocalOp.Check,2,a.Review),"expired authorization");
                }
                using(var a=new LocalProject(area,LocalOp.Source,2))MustReject(()=>a.Consume(LocalOp.Check,2,a.Review),"wrong operation");
                using(var a=new LocalProject(area,LocalOp.Check,2))MustReject(()=>a.Consume(LocalOp.Check,2,a.Review+" & start"),"altered arguments");
                foreach(string bad in new[]{area+@"\..\x",area+" & calc",area+":data",@"\\remote\share",area+"."})
                    MustReject(()=>new LocalProject(bad,LocalOp.Source,0).Dispose(),"path");
                string alias=Path.Combine(area,"alias");
                Check(CreateHardLink(alias,file,IntPtr.Zero),"fixture hard link");
                MustReject(()=>new LocalProject(area,LocalOp.Check,0).Dispose(),"hard link");File.Delete(alias);
                string link=Environment.GetEnvironmentVariable("COVE_TEST_JUNCTION");
                Check((File.GetAttributes(link)&FileAttributes.ReparsePoint)!=0,"physical junction");
                MustReject(()=>new LocalProject(link,LocalOp.Source,0).Dispose(),"reparse directory");
                Console.WriteLine("PASS physical directory junction rejected");
                Check(!StaticMarkup(good).Contains("other.invalid")&&!StaticMarkup(good).Contains("secret")&&!StaticMarkup(good).Contains("onclick"),"static layout");
                File.WriteAllBytes(file,new byte[262145]);
                MustReject(()=>new LocalProject(area,LocalOp.Check,0).Dispose(),"oversized file");
                File.WriteAllText(file,good);
                Console.WriteLine("PASS locked scope, traversal, link, stale request, expiry, mutation, replay, size and inert markup");
                server=Fixture;Connect();
                await Until(()=>!loading&&core!=null&&core.DocumentTitle=="Synthetic sign in","alternate host");
                core.Navigate(Fixture+"/?coveEngine=claude");
                await Until(()=>!loading&&core.DocumentTitle=="Local fixture","other origin Code");
                await LocalRequest("open the project",true,"In Cove Code",0);
                server=Policy.Default;Connect();
                await Until(()=>!loading&&core!=null&&core.DocumentTitle=="Synthetic sign in","default host");
                core.Navigate(server+"/?coveEngine=codex");
                await Until(()=>!loading&&core.DocumentTitle=="Local fixture","Code workspace");
                await LocalRequest("run tests here & whoami",true,"In Cove Code",0);
                await LocalRequest("open the project",false,"",1);
                Check(qaNote=="","declined");
                await LocalRequest("open the project",true,"Bluebird",1);
                await LocalRequest("open the generated app",true,"Bluebird",1);
                Check(!qaNote.Contains("secret"),"no script text");
                Console.WriteLine("PASS Code textarea to This PC, reject injection, wrong origin and decline, real project viewer and isolated WebView2 static preview");
                await LocalRequest("run the tests here",true,"All four marker checks passed",1);
                Check(qaNote.Contains("Exit 0  stdout: 1"),"count");
                File.WriteAllText(file,"<body>fixture</body>\r\n");
                await LocalRequest("run tests here",true,"Exit 1  stdout: 0",1);
                qaCancel=true;
                await LocalRequest("run tests here",true,"Cancelled.",1);qaCancel=false;
                Check(!qaNote.Contains("markers missing"),"cancel classified separately");
                LocalCheck.OnResume=delegate{};
                var timed=await Task.Run(()=>LocalCheck.Run(0,Encoding.ASCII.GetBytes(good),CancellationToken.None,1));
                LocalCheck.OnResume=null;
                Check(timed.TimedOut,"timeout");
                Console.WriteLine("PASS genuine Windows LPAC FIND via approved Code request, stdout, exit 0/1, Cancel during command and timeout");
            }finally{if(File.Exists(file))File.Delete(file);if(Directory.GetFileSystemEntries(area).Length==0)Directory.Delete(area);}
        }
    }
}
