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
        static long Stamp(object o){Require(o is int||o is long);long x=Convert.ToInt64(o);Require(x>0&&x<=Now()+300000);return x;}
        static object[] Arr(object o,int max){var v=o as object[];Require(v!=null&&v.Length<=max);return v;}
        static object Pair(object o,bool cloud){var p=Dict(o,"used","limit","approx");double u=Num(At(p,"used")),l=Num(At(p,"limit"));Require(l>0&&(!cloud||l==10000));return new{used=u,limit=l,approx=Bool(At(p,"approx"))};}
        internal static string Canonical(string raw,bool disk){
            Require(raw!=null&&Utf8.GetByteCount(raw)<=MaxBytes);
            var d=Dict(Json().DeserializeObject(raw),"version","origin","enabled","accounts","writtenAt");
            Require(Num(At(d,"version"))==1&&Str(At(d,"origin"),100)==Origin);
            long at=disk?Stamp(At(d,"writtenAt")):Now();Require(disk||!d.ContainsKey("writtenAt"));
            bool enabled=Bool(At(d,"enabled"));var accounts=new List<object>();
            foreach(var o in Arr(At(d,"accounts"),12)){
                Require(enabled);var a=Dict(o,"provider","label","paused","auto","snapshot");
                var provider=Str(At(a,"provider"),20);Require(provider=="google"||provider=="cloudflare");
                object snap=null,old=At(a,"snapshot");if(old!=null){
                    var sd=Dict(old,"at","data");long read=Stamp(At(sd,"at"));object value=At(sd,"data");
                    if(provider=="cloudflare")snap=new{at=read,data=Pair(value,true)};
                    else {var rows=new List<object>();foreach(object item in Arr(value,50)){
                        var row=Dict(item,"name","RPM","TPM","RPD");string name=Str(At(row,"name"),100);
                        Require(Regex.IsMatch(name,@"^(Gemini|Gemma)(?: |$)[\w .()+/-]{0,90}$",RegexOptions.IgnoreCase));
                        var clean=new Dictionary<string,object>{{"name",name}};foreach(string k in new[]{"RPM","TPM","RPD"})if(row.ContainsKey(k))clean[k]=Pair(row[k],false);
                        Require(clean.Count>1);rows.Add(clean);
                    }Require(rows.Count>0);snap=new{at=read,data=rows};}
                }
                accounts.Add(new{provider,label=Str(At(a,"label"),60),paused=Bool(At(a,"paused")),auto=Bool(At(a,"auto")),snapshot=snap});
            }
            if(disk&&(!enabled||Now()-at>1200000L))return null;
            return Json().Serialize(new{version=1,origin=Origin,enabled,writtenAt=at,accounts});
        }
        static string Folder(string root){return Path.Combine(root,"QuotaBridge");}
        internal static string Read(string root){try{
            var f=Path.Combine(Folder(root),"snapshot.json");if(!File.Exists(f)||new FileInfo(f).Length>MaxBytes)return null;
            if((File.GetAttributes(root)&FileAttributes.ReparsePoint)!=0||(File.GetAttributes(Folder(root))&FileAttributes.ReparsePoint)!=0||(File.GetAttributes(f)&FileAttributes.ReparsePoint)!=0)return null;
            return Canonical(File.ReadAllText(f,Utf8),true);
        }catch{return null;}}
        internal static void Write(string root,string raw){
            var clean=Canonical(raw,false);Directory.CreateDirectory(root);var folder=Folder(root);Directory.CreateDirectory(folder);
            Require((File.GetAttributes(root)&FileAttributes.ReparsePoint)==0&&(File.GetAttributes(folder)&FileAttributes.ReparsePoint)==0);
            var file=Path.Combine(folder,"snapshot.json");var tmp=Path.Combine(folder,Guid.NewGuid().ToString("N")+".tmp");
            using(var gate=new Mutex(false,@"Local\CoveQuotaBridgeSnapshot")){
                bool held=false;try{try{held=gate.WaitOne(2000);}catch(AbandonedMutexException){held=true;}Require(held);
                    if(File.Exists(file))Require((File.GetAttributes(file)&FileAttributes.ReparsePoint)==0);
                    File.WriteAllText(tmp,clean,Utf8);if(File.Exists(file))File.Replace(tmp,file,null);else File.Move(tmp,file);
                }finally{if(File.Exists(tmp))File.Delete(tmp);if(held)gate.ReleaseMutex();}
            }
        }
    }
}
