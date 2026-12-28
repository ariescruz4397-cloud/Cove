using System;
using System.Text;
using System.Text.RegularExpressions;
using System.IO;
using System.Windows.Forms;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace CoveDesktop {
    internal partial class Shell {
        Button here;
        int localEpoch;
        CancellationTokenSource localStop;
        Form localDialog;
        const string LocalHelp="In Cove Code, type “open the project”, “open the generated app” or “run the tests here” and click This PC instead of Send. Send targets MacNAS. Only local index.html projects are supported.";
        const string IntentScript=@"(()=>{
            if(window.top!==window||location.origin!=='https://192.168.100.92:8445'||location.pathname!=='/')return 0;
            const boxes=document.querySelectorAll('.desktop-workspace .composer-card textarea[aria-label=""Code request""]');
            const box=boxes[0];
            if(boxes.length!==1||box.disabled||!box.getClientRects().length||box.value.length>64)return 0;
            switch(box.value.trim().toLowerCase().replace(/[.!?]$/,'')){
              case 'open the project':case 'open project':return 1;
              case 'open the generated app':case 'open the app':case 'open preview':return 2;
              case 'run the tests here':case 'run tests here':return 3;
              default:return 0;
            }
        })()";
        void InvalidateLocal(){
            localEpoch++;
            if(localStop!=null)localStop.Cancel();
            if(localDialog!=null&&!localDialog.IsDisposed)localDialog.Close();
        }
        bool LocalContext(int id){
            if(id!=localEpoch||IsDisposed||failed||loading||core==null||server!=Policy.Default)return false;
            Uri u;return Uri.TryCreate(core.Source,UriKind.Absolute,out u)&&Policy.Local(server,core.Source)&&u.AbsolutePath=="/";
        }
        async Task<LocalOp> ReadIntent(int epoch){
            if(!LocalContext(epoch))return LocalOp.None;
            var code=await core.ExecuteScriptAsync(IntentScript);
            if(!LocalContext(epoch))return LocalOp.None;
            return code=="1"?LocalOp.Source:code=="2"?LocalOp.Preview:code=="3"?LocalOp.Check:LocalOp.None;
        }
        string SelectProject(){
#if QA
            return qaPick;
#else
            using(var choose=new FolderBrowserDialog{Description="This PC: select a local project. Cove checks the folder and index.html metadata before asking to read the file. No MacNAS access.",ShowNewFolderButton=false}){
                return choose.ShowDialog(this)==DialogResult.OK?choose.SelectedPath:null;
            }
#endif
        }
        Form LocalWindow(string caption){
            return new Form{Text="Cove Desktop  |  This PC  |  "+caption,Icon=Icon,Font=Font,
                StartPosition=FormStartPosition.CenterParent,Width=760,Height=490,MinimizeBox=false,
                MinimumSize=new System.Drawing.Size(510,350),BackColor=surface,ForeColor=ink};
        }
        TextBox LocalText(string value){
            return new TextBox{Multiline=true,Dock=DockStyle.Fill,ReadOnly=true,ScrollBars=ScrollBars.Vertical,
                Text=value,BackColor=surface,ForeColor=ink,ShortcutsEnabled=false};
        }
        bool ApproveLocal(string review){
            using(var f=LocalWindow("Review once"))
            using(var timer=new System.Windows.Forms.Timer{Interval=60000}){
                var bottom=new FlowLayoutPanel{Height=50,Dock=DockStyle.Bottom,Padding=new Padding(6)};
                var cancel=ActionButton("Cancel",125,delegate{f.DialogResult=DialogResult.Cancel;});
                var allow=ActionButton("Approve once",155,delegate{f.DialogResult=DialogResult.OK;},true);
                bottom.Controls.AddRange(new Control[]{cancel,allow});
                f.Controls.Add(LocalText(review));f.Controls.Add(bottom);
                f.CancelButton=cancel;f.ActiveControl=cancel;
                timer.Tick+=delegate{f.DialogResult=DialogResult.Cancel;};timer.Start();
#if QA
                f.Shown+=delegate{f.BeginInvoke(new Action(()=>{qaReviews++;if(qaApprove)allow.PerformClick();else cancel.PerformClick();}));};
#endif
                localDialog=f;try{return f.ShowDialog(this)==DialogResult.OK;}finally{localDialog=null;}
            }
        }
        void LocalNote(string message){
#if QA
            qaNote=message;
#else
            if(!IsDisposed)MessageBox.Show(this,message,"Cove Desktop | This PC",MessageBoxButtons.OK,MessageBoxIcon.Information);
#endif
        }
        async void LocalClick(object sender,EventArgs args){
            if(localStop!=null)return;
            int epoch=localEpoch;
            here.Enabled=false;
            using(var stop=new CancellationTokenSource()){
                localStop=stop;
                try{
                    var op=await ReadIntent(epoch);
                    if(op==LocalOp.None){LocalNote(LocalHelp);return;}
                    var directory=SelectProject();if(directory==null||!LocalContext(epoch))return;
                    byte[] bytes;string file;
                    using(var project=new LocalProject(directory,op,epoch)){
                        file=project.Entry;
                        string review=project.Review;
                        if(!ApproveLocal(review))return;
                        var confirmed=await ReadIntent(epoch);
                        if(confirmed!=op||!LocalContext(epoch)){LocalNote("Cove Code changed. Request cancelled.");return;}
                        bytes=project.Consume(confirmed,localEpoch,review);
                    }
                    stop.Token.ThrowIfCancellationRequested();
                    if(op==LocalOp.Check)await ShowChecks(bytes,stop);
                    else await ShowProject(file,Encoding.UTF8.GetString(bytes),op);
                }catch(OperationCanceledException){}
                catch(InvalidDataException e){LocalNote(e.Message);}
                catch(Exception){LocalNote("Local action stopped. Check the selected file, read access and Windows isolation support. No fallback was attempted.");}
                finally{
                    localStop=null;if(!IsDisposed)here.Enabled=true;
#if QA
                    qaDone++;
#endif
                }
            }
        }
        async Task ShowChecks(byte[] data,CancellationTokenSource stop){
            using(var f=LocalWindow("Static HTML checks")){
                var results=LocalText("Running locally. No project code executes.\r\n");
                var button=ActionButton("Cancel",120,delegate{if(CheckFinished(results))f.Close();else stop.Cancel();});
                var row=new FlowLayoutPanel{Dock=DockStyle.Bottom,Height=45};row.Controls.Add(button);
                f.Controls.Add(results);f.Controls.Add(row);
                f.FormClosing+=delegate(object sender,FormClosingEventArgs args){if(!CheckFinished(results))stop.Cancel();};
                var closed=new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                f.FormClosed+=delegate{closed.TrySetResult(true);};
                localDialog=f;f.Show(this);
#if QA
                if(qaCancel)LocalCheck.OnResume=()=>BeginInvoke(new Action(()=>button.PerformClick()));
#endif
                try{
                    bool pass=true,complete=true;
                    for(int i=0;i<LocalCheck.Markers.Length;i++){
                        stop.Token.ThrowIfCancellationRequested();
                        int chosen=i;
                        var r=await Task.Run(()=>LocalCheck.Run(chosen,data,stop.Token,3000));
                        if(f.IsDisposed)break;
                        results.AppendText(LocalCheck.Command(i)+"\r\nExit "+r.Code+"  stdout: "+r.Output+"  stderr: "+r.Error+"\r\n");
                        if(r.Cancelled||r.TimedOut){results.AppendText(r.Cancelled?"Cancelled.":"Timed out.");complete=false;break;}
                        if(r.Code!=0)pass=false;
                        if(r.Code!=0&&r.Code!=1){results.AppendText("Windows check failed. No fallback.");complete=false;break;}
                    }
                    if(!f.IsDisposed&&complete){
                        results.AppendText(pass?"All four marker checks passed.":"One or more HTML markers missing.");
                        results.AppendText(" These checks do not verify gameplay, scripts or a test suite.");
                    }
                }catch(OperationCanceledException){if(!f.IsDisposed)results.AppendText("Cancelled.");}
                catch(Exception){if(!f.IsDisposed)results.AppendText("Windows could not isolate, run or clean up the check. Check AppContainer and job support. No retry outside isolation.");}
                if(!f.IsDisposed){
                    results.Tag=true;button.Text="Close";
#if QA
                    qaNote=results.Text;f.Close();
#endif
                    await closed.Task;
                }
                localDialog=null;
#if QA
                LocalCheck.OnResume=null;
#endif
            }
        }
        static bool CheckFinished(TextBox t){return t.Tag is bool;}
        // Reconstruct only known structural tags. No source attributes, CSS, URLs,
        // executable content, foreign elements or unescaped text reach the renderer.
        internal static string StaticMarkup(string source){
            var timeout=TimeSpan.FromSeconds(1);
            var body=Regex.Match(source,@"<body\b[^>]*>([\s\S]*?)</body\s*>",RegexOptions.IgnoreCase,timeout);
            if(!body.Success)throw new InvalidDataException("Static preview requires an explicit HTML body. Open the project to inspect the source.");
            string safe=Regex.Replace(body.Groups[1].Value,@"<(script|style)\b[^>]*>[\s\S]*?</\1\s*>","",RegexOptions.IgnoreCase,timeout);
            var html=new StringBuilder("<!doctype html><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; base-uri 'none'; form-action 'none'\"><title>Cove static preview</title><body>");
            int pos=0,count=0;
            foreach(Match m in Regex.Matches(safe,"<[^<>]{0,1024}>",RegexOptions.None,timeout)){
                if(++count>4000)throw new InvalidDataException("This file is too complex for static preview.");
                html.Append(System.Net.WebUtility.HtmlEncode(safe.Substring(pos,m.Index-pos)));
                var tag=Regex.Match(m.Value,@"^<(/?)(article|section|header|footer|main|div|span|p|b|strong|em|i|br|hr|h[1-6]|ul|ol|li|table|tr|th|td|pre|code)(?=[\s/>])",RegexOptions.IgnoreCase|RegexOptions.CultureInvariant);
                if(tag.Success)html.Append(tag.Value.ToLowerInvariant()+">");
                pos=m.Index+m.Length;
            }
            return html.Append(System.Net.WebUtility.HtmlEncode(safe.Substring(pos))).Append("</body>").ToString();
        }
        async Task ShowProject(string file,string text,LocalOp op){
            bool preview=op==LocalOp.Preview;
            string html=preview?StaticMarkup(text):null;
            using(var f=LocalWindow(preview?"Static preview • no scripts or assets":"Project • read only")){
                f.Controls.Add(new Label{Text=file,UseMnemonic=false,Dock=DockStyle.Top,AutoEllipsis=true,Height=32});
                if(!preview){
                    f.Controls.Add(LocalText(text));f.Controls[1].BringToFront();
#if QA
                    f.Shown+=delegate{qaNote=f.Controls[0].Text;f.BeginInvoke(new Action(f.Close));};
#endif
                }else{
                    var browser=new WebView2{Dock=DockStyle.Fill};
                    f.Controls.Add(browser);browser.BringToFront();
                    var guard=new System.Windows.Forms.Timer{Interval=11000};
                    guard.Tick+=delegate{guard.Stop();if(!f.IsDisposed){LocalNote("Preview timed out.");f.Close();}};
                    f.FormClosed+=delegate{guard.Dispose();};
                    f.Shown+=async delegate{
                        guard.Start();
                        try{
                            var env=await CoreWebView2Environment.CreateAsync(null,Path.Combine(root,"StaticPreview"));
                            var opts=env.CreateCoreWebView2ControllerOptions();opts.IsInPrivateModeEnabled=true;
                            if(f.IsDisposed)return;
                            await browser.EnsureCoreWebView2Async(env,opts);
                            if(f.IsDisposed)return;
                            var w=browser.CoreWebView2;var s=w.Settings;
                            s.IsScriptEnabled=s.AreDevToolsEnabled=s.AreHostObjectsAllowed=s.IsWebMessageEnabled=false;
                            s.AreDefaultContextMenusEnabled=s.AreBrowserAcceleratorKeysEnabled=s.IsStatusBarEnabled=false;
                            w.Profile.IsGeneralAutofillEnabled=false;w.Profile.IsPasswordAutosaveEnabled=false;
                            w.PermissionRequested+=(o,e)=>e.State=CoreWebView2PermissionState.Deny;
                            w.LaunchingExternalUriScheme+=(o,e)=>e.Cancel=true;
                            w.NewWindowRequested+=(o,e)=>e.Handled=true;
                            w.DownloadStarting+=(o,e)=>e.Cancel=true;
                            w.FrameNavigationStarting+=(o,e)=>e.Cancel=true;
                            bool initial=true;
                            w.NavigationStarting+=(o,e)=>{
                                e.Cancel=!initial||e.IsRedirected||(e.Uri!="about:blank"&&!e.Uri.StartsWith("data:text/html",StringComparison.OrdinalIgnoreCase));
                                initial=false;
#if QA
                                if(e.Cancel)Console.WriteLine("Unexpected initial preview URI blocked");
#endif
                            };
                            w.AddWebResourceRequestedFilter("*",CoreWebView2WebResourceContext.All,CoreWebView2WebResourceRequestSourceKinds.All);
                            w.WebResourceRequested+=(o,e)=>e.Response=env.CreateWebResourceResponse(null,403,"Blocked","");
                            w.NavigationCompleted+=async (o,e)=>{
                                if(f.IsDisposed)return;
                                guard.Stop();
                                if(!e.IsSuccess){LocalNote("Static preview unavailable.");f.Close();return;}
#if QA
                                try{qaNote=await w.ExecuteScriptAsync("document.body.innerText");}finally{f.Close();}
#else
                                await Task.CompletedTask;
#endif
                            };
                            w.NavigateToString(html);
                        }catch{if(!f.IsDisposed){LocalNote("Static preview unavailable.");f.Close();}}
                    };
                }
                var closed=new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                f.FormClosed+=delegate{closed.TrySetResult(true);};
                localDialog=f;
                try{f.Show(this);await closed.Task;}finally{localDialog=null;}
            }
        }
    }
}
