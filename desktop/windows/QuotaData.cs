using System;
using System.IO;
using System.Text;
using System.Web.Script.Serialization;
using System.Collections.Generic;
using System.Globalization;
using System.Text.RegularExpressions;
using System.Threading;
namespace CoveDesktop {
    internal static class QuotaData {
        internal const string Origin="https://192.168.100.92:8445";
        internal const int MaxBytes=256*1024;
        internal static readonly UTF8Encoding Utf8=new UTF8Encoding(false,true);
        static long Now(){return (DateTime.UtcNow.Ticks-621355968000000000L)/10000L;}
        static JavaScriptSerializer Json(){return new JavaScriptSerializer{MaxJsonLength=MaxBytes,RecursionLimit=12};}
        static void Require(bool ok){if(!ok)throw new InvalidDataException("Invalid quota envelope");}
        static Dictionary<string,object> Dict(object o,params string[] keys){var d=o as Dictionary<string,object>;Require(d!=null);foreach(string k in d.Keys)Require(Array.IndexOf(keys,k)>=0);return d;}
        static object At(Dictionary<string,object> d,string k){object v;return d.TryGetValue(k,out v)?v:null;}
        static bool Bool(object o){Require(o is bool);return (bool)o;}
        static string Str(object o,int max){var s=o as string;Require(s!=null&&s.Length>0&&s.Length<=max&&!Regex.IsMatch(s,@"[\x00-\x1f\x7f]"));return s;}
        static double Num(object o){Require(o is int||o is long||o is double||o is decimal);double x=Convert.ToDouble(o,CultureInfo.InvariantCulture);Require(!Double.IsNaN(x)&&!Double.IsInfinity(x)&&x>=0&&x<=1e12);return x;}
        static long Stamp(object o){Require(o is int||o is long);long x=Convert.ToInt64(o);Require(x>0&&x<=Now());return x;}
        static object[] Arr(object o,int max){var v=o as object[];Require(v!=null&&v.Length<=max);return v;}
        static object Pair(object o,bool cloud){var p=Dict(o,"used","limit","approx");double u=Num(At(p,"used")),l=Num(At(p,"limit"));Require(l>0&&(!cloud||l==10000));return new{used=u,limit=l,approx=Bool(At(p,"approx"))};}
        internal static string Canonical(string raw,bool disk){
            Require(raw!=null&&Utf8.GetByteCount(raw)<=MaxBytes);
            Grammar.Validate(raw);
            var d=Dict(Json().DeserializeObject(raw),"version","origin","enabled","accounts","writtenAt","channel","sentAt");
            var channel=Str(At(d,"channel"),32);
            Require(Regex.IsMatch(channel,@"\A[a-f0-9]{32}\z"));
            Require(Num(At(d,"version"))==1&&Str(At(d,"origin"),100)==Origin);
            long at=Stamp(At(d,disk?"writtenAt":"sentAt"));
            Require(!d.ContainsKey(disk?"sentAt":"writtenAt") && (disk || Now()-at<=30000));
            bool enabled=Bool(At(d,"enabled"));var accounts=new List<object>();
            foreach(var o in Arr(At(d,"accounts"),12)){
                Require(enabled);var a=Dict(o,"provider","label","paused","auto","snapshot");
                var provider=Str(At(a,"provider"),20);Require(provider=="google"||provider=="cloudflare");
                object snap=null,old=At(a,"snapshot");if(old!=null){
                    var sd=Dict(old,"at","data");long read=Stamp(At(sd,"at"));Require(read<=at);object value=At(sd,"data");
                    if(provider=="cloudflare")snap=new{at=read,data=Pair(value,true)};
                    else {var rows=new List<object>();foreach(object item in Arr(value,50)){
                        var row=Dict(item,"name","RPM","TPM","RPD");string name=Str(At(row,"name"),100);
                        Require(Regex.IsMatch(name,@"\A(Gemini|Gemma)[ -][a-zA-Z0-9][a-zA-Z0-9 .-]{0,89}\z",RegexOptions.IgnoreCase|RegexOptions.CultureInvariant));
                        var clean=new Dictionary<string,object>{{"name",name}};foreach(string k in new[]{"RPM","TPM","RPD"})if(row.ContainsKey(k))clean[k]=Pair(row[k],false);
                        Require(clean.Count>1);rows.Add(clean);
                    }Require(rows.Count>0);snap=new{at=read,data=rows};}
                }
                var label=Str(At(a,"label"),12);
                Require(Regex.IsMatch(label,@"\AMapping (?:[1-9]|1[0-2])\z"));
                accounts.Add(new{provider,label,paused=Bool(At(a,"paused")),auto=Bool(At(a,"auto")),snapshot=snap});
            }
            if(disk&&(!enabled||Now()-at>=1200000L))return null;
            var result=Json().Serialize(new{version=1,origin=Origin,enabled,writtenAt=at,channel,accounts});
            Require(Utf8.GetByteCount(result)<=MaxBytes);return result;
        }
        static string Folder(string root){return Path.Combine(root,"QuotaBridge");}
        // JavaScriptSerializer also accepts unquoted keys and duplicate properties.
        // Native messages are a bounded subset of JSON with ASCII field names.
        sealed class Grammar {
            string s; int i;
            static readonly Regex token=new Regex(@"\G(?:true|false|null|-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?)",RegexOptions.CultureInvariant);
            bool Eat(char c){
                while(i<s.Length && " \n\r\t".IndexOf(s[i])>=0)i++;
                if(i==s.Length||s[i]!=c)return false;
                i++;return true;
            }
            string Text(){
                Require(Eat('"'));int start=i;
                while(i<s.Length && s[i]!='"'){
                    Require(s[i]>=' ' && s[i]!='\\');i++;
                }
                Require(i<s.Length);return s.Substring(start,i++-start);
            }
            void Value(int depth){
                Require(depth<=10);
                if(Eat('{')){
                    var keys=new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    if(Eat('}'))return;
                    do{Require(keys.Add(Text())&&Eat(':'));Value(depth+1);}while(Eat(','));
                    Require(Eat('}'));
                }else if(Eat('[')){
                    if(Eat(']'))return;
                    do{Value(depth+1);}while(Eat(','));
                    Require(Eat(']'));
                }else if(i<s.Length&&s[i]=='"'){Text();}
                else{var m=token.Match(s,i);Require(m.Success);i+=m.Length;}
            }
            internal static void Validate(string text){
                var p=new Grammar{s=text};p.Value(0);p.Eat('\0');Require(p.i==text.Length && text.IndexOf('\0')<0);
            }
        }
        static void Safe(string path){Require((File.GetAttributes(path)&FileAttributes.ReparsePoint)==0);}
        static string LoadFile(string file){
            Safe(file);
            using(var f=new FileStream(file,FileMode.Open,FileAccess.Read,FileShare.Read|FileShare.Delete)){
                Require(f.Length>0&&f.Length<=MaxBytes);
                var b=new byte[(int)f.Length];int at=0;
                while(at<b.Length){int n=f.Read(b,at,b.Length-at);Require(n>0);at+=n;}
                return Utf8.GetString(b);
            }
        }
        internal static string Read(string root){try{
            Safe(root);Safe(Folder(root));
            var json=Canonical(LoadFile(Path.Combine(Folder(root),"snapshot.json")),true);
            if(json==null)return null;
            var safe=Json().DeserializeObject(json) as Dictionary<string,object>;
            safe.Remove("channel");
            return Json().Serialize(safe);
        }catch{return null;}}
        internal static void Write(string root,string raw){
            var clean=Canonical(raw,false);
            Directory.CreateDirectory(root);Safe(root);
            var folder=Folder(root);Directory.CreateDirectory(folder);Safe(folder);
            var file=Path.Combine(folder,"snapshot.json");var tmp=Path.Combine(folder,Guid.NewGuid().ToString("N")+".tmp");
            using(var gate=new Mutex(false,@"Local\CoveQuotaBridgeSnapshot")){
                bool held=false;
                try{
                    try{held=gate.WaitOne(3000);}catch(AbandonedMutexException){held=true;}
                    Require(held);
                    if(File.Exists(file)){
                        var previous=LoadFile(file);
                        Canonical(previous,true);
                        var old=Json().DeserializeObject(previous) as Dictionary<string,object>;
                        var next=Json().DeserializeObject(clean) as Dictionary<string,object>;
                        var before=Stamp(old["writtenAt"]);var after=Stamp(next["writtenAt"]);
                        Require(after>=before);
                        if(Bool(old["enabled"]) && Now()-before<1200000L)
                            Require((string)old["channel"]==(string)next["channel"]);
                        if(!Bool(old["enabled"]) && Bool(next["enabled"]))Require(after>before);
                    }
                    using(var stream=new FileStream(tmp,FileMode.CreateNew,FileAccess.Write,FileShare.None)){
                        var bytes=Utf8.GetBytes(clean);stream.Write(bytes,0,bytes.Length);
                    }
                    if(File.Exists(file))File.Replace(tmp,file,null);else File.Move(tmp,file);
                }finally{if(held)gate.ReleaseMutex();if(File.Exists(tmp))File.Delete(tmp);}
            }
        }
    }
}
