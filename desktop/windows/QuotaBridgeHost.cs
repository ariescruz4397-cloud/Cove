using System;
using System.IO;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
using System.Collections.Generic;
namespace CoveDesktop {
    internal static class QuotaBridgeHost {
        static byte[] ReadExact(Stream stream,int n){var b=new byte[n];int i=0;while(i<n){int c=stream.Read(b,i,n-i);if(c==0)throw new EndOfStreamException();i+=c;}return b;}
        static bool Caller(string[] args){try{
            if(args.Length<1||args.Length>2||
               (args.Length==2&&!Regex.IsMatch(args[1],@"\A--parent-window=[0-9]{1,20}\z"))||!Regex.IsMatch(args[0],@"\Achrome-extension://[a-p]{32}/\z"))return false;
            var path=Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"QuotaBridgeHost.json");if(!File.Exists(path)||(File.GetAttributes(path)&FileAttributes.ReparsePoint)!=0||new FileInfo(path).Length>4096)return false;
            var d=new JavaScriptSerializer().DeserializeObject(File.ReadAllText(path)) as Dictionary<string,object>;
            var origins=d["allowed_origins"] as object[];return (string)d["type"]=="stdio" &&
                string.Equals((string)d["path"],System.Reflection.Assembly.GetExecutingAssembly().Location,StringComparison.OrdinalIgnoreCase) &&
                (string)d["name"]=="com.cove.quota_bridge"&&origins!=null&&origins.Length==1&&(string)origins[0]==args[0];
        }catch{return false;}}
        static int Main(string[] args){
            bool ok=false;
            try{if(Caller(args)){var input=Console.OpenStandardInput();int size=BitConverter.ToInt32(ReadExact(input,4),0);if(size>0&&size<=QuotaData.MaxBytes){
                var payload=QuotaData.Utf8.GetString(ReadExact(input,size));
#if QA
                var root=Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"isolated");
#else
                var root=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),"Cove Desktop");
#endif
                QuotaData.Write(root,payload);ok=true;
            }}}catch{};
            try{var output=Console.OpenStandardOutput();var response=QuotaData.Utf8.GetBytes(ok?"{\"ok\":true}":"{\"ok\":false}");output.Write(BitConverter.GetBytes(response.Length),0,4);output.Write(response,0,response.Length);output.Flush();}catch{return 1;}
            return 0;
        }
    }
}
