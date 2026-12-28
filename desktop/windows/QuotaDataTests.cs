using System;
using System.IO;
namespace CoveDesktop {
    internal static class QuotaDataTests {
        static void Check(bool v,string n){if(!v)throw new Exception(n);}
        static bool Reject(string input){try{QuotaData.Canonical(input,false);return false;}catch{return true;}}
        static int Main(){
            var root=Path.Combine(Path.GetTempPath(),"CoveQuotaSynthetic-"+Guid.NewGuid().ToString("N"));
            long now=(DateTime.UtcNow.Ticks-621355968000000000L)/10000L;
            string prefix="{\"sentAt\":"+now+",\"channel\":\""+new string('b',32)+"\",";
            string raw=prefix+"\"version\":1,\"origin\":\"https://192.168.100.92:8445\",\"enabled\":true,\"accounts\":[{\"provider\":\"cloudflare\",\"label\":\"Mapping 1\",\"paused\":false,\"auto\":true,\"snapshot\":{\"at\":"+now+",\"data\":{\"used\":4580,\"limit\":10000,\"approx\":true}}}]}";
            try{
                QuotaData.Write(root,raw);Check(QuotaData.Read(root).Contains("4580"),"roundtrip");
                Check(Reject(raw.Replace("\"label\":","\"url\":\"secret\",\"label\":")),"extra field");
                Check(Reject(raw.Replace("10000","50")),"invalid Cloudflare limit");
                Check(Reject(raw.Replace("4580","\"4580\"")),"invalid number");
                Check(Reject(raw.Replace("192.168.100.92","192.168.100.93")),"wrong origin");
                var path=Path.Combine(root,"QuotaBridge","snapshot.json");var saved=File.ReadAllText(path);var expired=System.Text.RegularExpressions.Regex.Replace(saved.Replace(now.ToString(),(now-1200002).ToString()),"\"writtenAt\":\\d+","\"writtenAt\":"+(now-1200001));File.WriteAllText(path,expired);Check(QuotaData.Read(root)==null,"expired");
                File.WriteAllText(path,saved);
                QuotaData.Write(root,prefix+"\"version\":1,\"origin\":\"https://192.168.100.92:8445\",\"enabled\":false,\"accounts\":[]}");Check(QuotaData.Read(root)==null,"revoked");
                Console.WriteLine("PASS native validation, fixed origin, roundtrip, malformed extra field, expiry, revoke");return 0;
            }finally{if(Directory.Exists(root)){var f=Path.Combine(root,"QuotaBridge","snapshot.json");if(File.Exists(f))File.Delete(f);var d=Path.Combine(root,"QuotaBridge");if(Directory.Exists(d))Directory.Delete(d);Directory.Delete(root);}}
        }
    }
}
