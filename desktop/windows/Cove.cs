using System;
using System.IO;
using System.Drawing;
using System.Diagnostics;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using Microsoft.Win32;
using System.Reflection;

[assembly:AssemblyTitle("Cove")]
[assembly:AssemblyProduct("Cove Desktop")]
[assembly:AssemblyVersion("1.1.0.0")]
[assembly:AssemblyFileVersion("1.1.0.0")]

namespace CoveDesktop {
    internal partial class Shell : Form {
        [STAThread] internal static void Main() {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new Shell());
        }
        internal string root = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Cove Desktop");
        const string Accent = "#BA5838";
        readonly Color surface, ink, muted, tile;
        readonly FlowLayoutPanel bar = new FlowLayoutPanel();
        readonly Panel content = new Panel();
        readonly TableLayoutPanel screen = new TableLayoutPanel();
        readonly Label headline = new Label(), detail = new Label(), location = new Label();
        readonly Button back, forward, refresh, home, settings, retry;
        readonly Timer deadline = new Timer {Interval=30000};
        readonly Timer quotaTimer = new Timer {Interval=10000};
        bool quotaBusy;
        WebView2 view;
        CoreWebView2 core;
        string server;
        bool invalidCertificate, failed, loading;
        ulong current;
        int generation;

        static bool Dark() {
            try { return (int)Registry.GetValue(@"HKEY_CURRENT_USER\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize","AppsUseLightTheme",1)==0; }
            catch { return false; }
        }
        Button ActionButton(string label, int width, EventHandler handler, bool primary=false) {
            var b = new Button {Text=label,AccessibleName=label,Width=width,Height=32,
                Margin=new Padding(2,0,2,0),FlatStyle=FlatStyle.Flat, UseVisualStyleBackColor=false,
                BackColor=primary ? ColorTranslator.FromHtml(Accent):tile, ForeColor=primary ? Color.White:ink, Cursor=Cursors.Hand};
            b.FlatAppearance.BorderSize=0;
            b.Click+=handler;
            return b;
        }
        void Nav(Button b,string glyph,string help) {
            b.Text=glyph;
            b.Font=new Font("Segoe MDL2 Assets",11);
            tip.SetToolTip(b,help);
            bar.Controls.Add(b);
        }
        readonly ToolTip tip = new ToolTip();
        Shell() {
            Text="Cove";
            Icon=Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            Font=new Font("Segoe UI",10);
            AutoScaleMode=AutoScaleMode.Dpi;
            AutoScaleDimensions=new SizeF(96,96);
            StartPosition=FormStartPosition.CenterScreen;
            MinimumSize=new Size(680,490);
            var bounds=Screen.PrimaryScreen.WorkingArea;
            Size=new Size(Math.Min(1280,bounds.Width-32), Math.Min(850,bounds.Height-32));
            bool dark=Dark();
            surface=ColorTranslator.FromHtml(dark?"#1B1C1F":"#FBFAF7");
            ink=ColorTranslator.FromHtml(dark?"#FBFAF7":"#212327");
            muted=ColorTranslator.FromHtml(dark?"#C9C7C5":"#535960");
            tile=ColorTranslator.FromHtml(dark?"#303135":"#ECEAE5");
            BackColor=surface; ForeColor=ink;
            bar.Dock=DockStyle.Top; bar.Height=50;bar.Padding=new Padding(10,9,0,0);bar.WrapContents=false;
            bar.Controls.Add(new PictureBox{Image=Icon.ToBitmap(), SizeMode=PictureBoxSizeMode.Zoom, Width=27,Height=27,Margin=new Padding(2,2,3,0)});
            bar.Controls.Add(new Label{Text="Cove",Font=new Font("Segoe UI",12,FontStyle.Bold),Width=58,Height=32,Margin=new Padding(2,0,10,0),TextAlign=ContentAlignment.MiddleLeft});
            back=ActionButton("Back",34,delegate{if(core!=null && core.CanGoBack)core.GoBack();});
            forward=ActionButton("Forward",34,delegate{if(core!=null && core.CanGoForward)core.GoForward();});
            home=ActionButton("Home",34,delegate{if(core!=null)core.Navigate(server+"/");else Connect();});
            refresh=ActionButton("Reload",34,delegate{RefreshPage();});
            Nav(back,"\uE72B","Back  Alt+Left");Nav(forward,"\uE72A","Forward  Alt+Right");
            Nav(home,"\uE80F","Home  Alt+Home");Nav(refresh,"\uE72C","Reload  Ctrl+R");
            location.ForeColor=muted;location.TextAlign=ContentAlignment.MiddleLeft;location.Height=32;
            location.Margin=new Padding(12,0,0,0);location.AutoEllipsis=true;bar.Controls.Add(location);
            settings=ActionButton("Server",78,delegate{Configure();});
            bar.Controls.Add(settings);
            here=ActionButton("This PC",82,LocalClick);
            tip.SetToolTip(here,LocalHelp);bar.Controls.Add(here);
            bar.SizeChanged+=delegate{FitBar();};
            content.Dock=DockStyle.Fill;
            Controls.Add(content);Controls.Add(bar);
            screen.Dock=DockStyle.Fill;screen.BackColor=surface;
            screen.ColumnCount=1;screen.ColumnStyles.Add(new ColumnStyle(SizeType.Percent,100));
            screen.RowCount=6;
            foreach(int h in new[]{0,64,58,74,44,0})screen.RowStyles.Add(new RowStyle(h==0?SizeType.Percent:SizeType.Absolute,h==0?50:h));
            screen.Controls.Add(new PictureBox{Image=Icon.ToBitmap(),SizeMode=PictureBoxSizeMode.Zoom,Size=new Size(52,52),Anchor=AnchorStyles.None},0,1);
            headline.Font=new Font("Segoe UI",20,FontStyle.Bold);
            headline.Dock=DockStyle.Fill;headline.TextAlign=ContentAlignment.MiddleCenter;screen.Controls.Add(headline,0,2);
            detail.ForeColor=muted;detail.Font=new Font("Segoe UI",11);detail.Dock=DockStyle.Fill;detail.TextAlign=ContentAlignment.TopCenter;
            screen.Controls.Add(detail,0,3);
            retry=ActionButton("Try again",130,delegate{RefreshPage();},true);retry.Anchor=AnchorStyles.None;
            screen.Controls.Add(retry,0,4);content.Controls.Add(screen);
            deadline.Tick+=delegate{deadline.Stop();if(loading){Problem("Connection timed out","Check your private network and server, then try again.");if(core!=null)core.Stop();}};
            Shown+=delegate{FitBar();server=Policy.Load(root);Connect();};
            quotaTimer.Tick+=delegate{PaintQuota();};quotaTimer.Start();
            FormClosed+=delegate{InvalidateLocal();generation++;deadline.Dispose();quotaTimer.Dispose();tip.Dispose();if(view!=null)view.Dispose();};
#if QA
            SetupTest();
#endif
        }
        void FitBar(){
            int w=bar.ClientSize.Width-bar.Padding.Horizontal-10;
            foreach(Control c in bar.Controls) w-=c.Margin.Horizontal+(c==location?0:c.Width);
            location.Width=Math.Max(60,w);
        }
        void Buttons(){
            back.Enabled=core!=null && core.CanGoBack;
            forward.Enabled=core!=null && core.CanGoForward;
            home.Enabled=refresh.Enabled=server!=null;
        }
        void ShowStatus(string title,string body,bool canRetry) {
            headline.Text=title;detail.Text=body;retry.Visible=canRetry;screen.Visible=true;screen.BringToFront();
            if(view!=null)view.Visible=false;
        }
        void Problem(string title,string body) {
            InvalidateLocal();
            loading=false;failed=true;deadline.Stop();
            location.Text=server==null?"Choose a private server":"Offline   "+server;
            ShowStatus(title,body,server!=null);
        }
        void BeginLoad(){
            InvalidateLocal();
            failed=false;loading=true;invalidCertificate=false;
            location.Text="Connecting   "+server;
            ShowStatus("Connecting to Cove",server,false);deadline.Stop();deadline.Start();
        }
        void RefreshPage(){
            if(core==null || failed)Connect();else core.Reload();
        }
        async void Connect() {
            int id=++generation;
            deadline.Stop();core=null;
            if(view!=null){content.Controls.Remove(view);view.Dispose();view=null;}
            Buttons();
            if(server==null){Problem("Check your server address","Use Server to choose a private HTTPS address.");return;}
            BeginLoad();
            try {
                string folder=Policy.Profile(root,server);
                var web=new WebView2{Dock=DockStyle.Fill,DefaultBackgroundColor=surface};
                view=web;content.Controls.Add(web);screen.BringToFront();
                var env=await CoreWebView2Environment.CreateAsync(null,folder);
                if(id!=generation || failed)return;
                await web.EnsureCoreWebView2Async(env);
                if(id!=generation || failed)return;
                core=web.CoreWebView2;
                var s=core.Settings;
                s.AreDevToolsEnabled=false;s.AreHostObjectsAllowed=false;s.IsWebMessageEnabled=false;
                s.AreBrowserAcceleratorKeysEnabled=false;s.IsBuiltInErrorPageEnabled=false;
                s.AreDefaultContextMenusEnabled=false;s.IsStatusBarEnabled=false;
                core.Profile.IsGeneralAutofillEnabled=false;core.Profile.IsPasswordAutosaveEnabled=false;
                core.PermissionRequested+=(o,e)=>{e.State=CoreWebView2PermissionState.Deny;};
                core.LaunchingExternalUriScheme+=(o,e)=>{e.Cancel=true;};
                core.ServerCertificateErrorDetected+=(o,e)=>{
                    e.Action=CoreWebView2ServerCertificateErrorAction.Cancel;
                    if(id==generation)invalidCertificate=true;
                };
                core.AddWebResourceRequestedFilter("*",CoreWebView2WebResourceContext.All,
                    CoreWebView2WebResourceRequestSourceKinds.All);
                core.WebResourceRequested+=(o,e)=>{
                    string url=e.Request.Uri;
                    if(!Policy.Local(server,url,true) && !url.StartsWith("blob:"+server+"/",StringComparison.OrdinalIgnoreCase)
                       && !url.StartsWith("data:",StringComparison.OrdinalIgnoreCase) && url!="about:blank")
                        e.Response=env.CreateWebResourceResponse(null,403,"Blocked","Cache-Control: no-store");
                };
                core.FrameNavigationStarting+=(o,e)=>{
                    if(!Policy.Local(server,e.Uri) && e.Uri!="about:blank" && e.Uri!="about:srcdoc" &&
                       !e.Uri.StartsWith("blob:"+server+"/",StringComparison.OrdinalIgnoreCase))e.Cancel=true;
                };
                core.NewWindowRequested+=(o,e)=>{
                    e.Handled=true;
                    if(!e.IsUserInitiated || id!=generation)return;
                    string url=e.Uri;
                    if(Policy.Local(server,url))BeginInvoke(new Action(()=>{if(id==generation)core.Navigate(url);}));
                    else OfferExternal(url,id);
                };
                core.NavigationStarting+=(o,e)=>{
                    if(id!=generation || !Policy.Local(server,e.Uri)){
                        e.Cancel=true;if(e.IsUserInitiated && !e.IsRedirected)OfferExternal(e.Uri,id);return;
                    }
                    current=e.NavigationId;BeginLoad();
                };
                core.NavigationCompleted+=(o,e)=>{
                    if(id!=generation || e.NavigationId!=current || failed)return;
                    deadline.Stop();loading=false;Buttons();
                    if(invalidCertificate){Problem("Certificate not trusted","Check the server certificate and your device clock.\nCove will not bypass a TLS warning.");return;}
                    if(!e.IsSuccess || e.HttpStatusCode>=400 || !Policy.Local(server,core.Source)) {
                        Problem("Can’t reach Cove",e.HttpStatusCode>=400?"Server returned HTTP "+e.HttpStatusCode+". Check the address or try again.":"Connect to the private network and check the server address.");return;
                    }
                    screen.Visible=false;web.Visible=true;web.Focus();location.Text=server;PaintQuota();
                };
                core.HistoryChanged+=(o,e)=>{if(id==generation){InvalidateLocal();Buttons();PaintQuota();}};
                core.ProcessFailed+=(o,e)=>{if(id==generation && (e.ProcessFailedKind==CoreWebView2ProcessFailedKind.BrowserProcessExited ||
                    e.ProcessFailedKind==CoreWebView2ProcessFailedKind.RenderProcessExited))
                    Problem("Cove stopped responding","Try again to reconnect to your server.");};
                core.DownloadStarting+=(o,e)=>{
                    if(!Policy.Local(server,e.DownloadOperation.Uri) &&
                       !e.DownloadOperation.Uri.StartsWith("blob:"+server+"/",StringComparison.OrdinalIgnoreCase))e.Cancel=true;
                };
#if QA
                TestNetwork(env);
#endif
                core.Navigate(server+"/");
            } catch(Exception) {
                if(id==generation)Problem("Cove could not start","Check Microsoft Edge WebView2 Runtime and access to local app storage.");
            }
        }
        async void PaintQuota(){
            if(quotaBusy||core==null||loading||failed||server!=QuotaData.Origin)return;
            Uri u;if(!Uri.TryCreate(core.Source,UriKind.Absolute,out u)||!Policy.Local(server,core.Source)||u.AbsolutePath!="/cove/quotas")return;
            quotaBusy=true;try{
                var json=QuotaData.Read(root);var payload=json==null?"null":"\""+Convert.ToBase64String(QuotaData.Utf8.GetBytes(json))+"\"";
                string code;using(var stream=Assembly.GetExecutingAssembly().GetManifestResourceStream("CoveQuotaPanel.js"))using(var reader=new StreamReader(stream))code=reader.ReadToEnd();
                // No inbound native web messaging or host-object bridge. Guard exact origin and route again inside the script.
                await core.ExecuteScriptAsync(code.Replace("/*PAYLOAD*/null",payload));
            }catch{}finally{quotaBusy=false;}
        }
        void OfferExternal(string url,int id){
            if(!Policy.External(server,url))return;
            var u=new Uri(url);
            BeginInvoke(new Action(delegate{
                if(id!=generation)return;
                if(MessageBox.Show(this,"Open this site in your default browser?\n\nhttps://"+u.IdnHost,
                    "Leave Cove",MessageBoxButtons.YesNo,MessageBoxIcon.Question,MessageBoxDefaultButton.Button2)!=DialogResult.Yes)return;
                try{Process.Start(new ProcessStartInfo(u.AbsoluteUri){UseShellExecute=true});}
                catch{MessageBox.Show(this,"Could not open the default browser.","Cove");}
            }));
        }
        void Configure() {
            using(var dialog=new Form{Text="Cove server",Icon=Icon,StartPosition=FormStartPosition.CenterParent,FormBorderStyle=FormBorderStyle.FixedDialog,
                    MaximizeBox=false,MinimizeBox=false,ClientSize=new Size(463,235),Font=Font,BackColor=surface,ForeColor=ink}){
                var label=new Label{Text="Private HTTPS server",Font=new Font(Font,FontStyle.Bold),AutoSize=true,Location=new Point(20,18)};
                var field=new TextBox{Text=server??Policy.Default,Location=new Point(20,53),Width=422,BackColor=tile,ForeColor=ink,AccessibleName="Server URL"};
                var note=new Label{Text="Private IPv4 and optional port. Switching servers reloads Cove with a separate sign-in.",Location=new Point(20,90),Size=new Size(420,68),ForeColor=muted};
                var save=ActionButton("Connect",112,null,true);save.Location=new Point(330,180);
                var cancel=ActionButton("Cancel",92,null);cancel.Location=new Point(227,180);cancel.DialogResult=DialogResult.Cancel;
                save.Click+=delegate{
                    string next=Policy.Server(field.Text);
                    if(next==null){note.Text="Enter a private HTTPS address only.\nExample: "+Policy.Default;field.Focus();return;}
                    try {Policy.Save(root,next);}
                    catch {note.Text="Unable to save settings in local app storage.";return;}
                    server=next;dialog.DialogResult=DialogResult.OK;
                };
                dialog.Controls.AddRange(new Control[]{label,field,note,save,cancel});dialog.AcceptButton=save;dialog.CancelButton=cancel;
                if(dialog.ShowDialog(this)==DialogResult.OK)Connect();
            }
        }
        protected override bool ProcessCmdKey(ref Message msg,Keys keys) {
            if(keys==(Keys.Alt|Keys.Left))back.PerformClick();
            else if(keys==(Keys.Alt|Keys.Right))forward.PerformClick();
            else if(keys==(Keys.Alt|Keys.Home))home.PerformClick();
            else if(keys==(Keys.Control|Keys.R)||keys==Keys.F5)refresh.PerformClick();
            else if(keys==(Keys.Control|Keys.Oemcomma))settings.PerformClick();
            else return base.ProcessCmdKey(ref msg,keys);
            return true;
        }
    }
}
