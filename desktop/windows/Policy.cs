using System;
using System.IO;
using System.Net;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;

namespace CoveDesktop {
    internal static class Policy {
        internal const string Default = "https://192.168.100.92:8445";
        internal static string Server(string input) {
            string s = (input ?? "").Trim();
            if (!Regex.IsMatch(s, @"\Ahttps://(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?::[1-9][0-9]{0,4})?/?\z", RegexOptions.IgnoreCase)) return null;
            Uri uri;
            IPAddress ip;
            string host = s.Substring(8).Split(':','/')[0];
            if (!Uri.TryCreate(s, UriKind.Absolute, out uri) || uri.Port < 1 ||
                !IPAddress.TryParse(host, out ip) || ip.ToString() != host || uri.Host != host) return null;
            var b = ip.GetAddressBytes();
            if (!(b[0] == 10 || (b[0] == 172 && b[1] >= 16 && b[1] <= 31) ||
                  (b[0] == 192 && b[1] == 168))) return null;
            return uri.GetLeftPart(UriPartial.Authority);
        }
        internal static bool Local(string server, string url, bool resource = false) {
            Uri u;
            if (server == null || !Uri.TryCreate(url,UriKind.Absolute,out u) || u.UserInfo.Length != 0) return false;
            if (resource && u.Scheme == "wss") return ("https://" + u.Authority) == server;
            return u.Scheme == "https" && u.GetLeftPart(UriPartial.Authority) == server;
        }
        internal static bool External(string server, string url) {
            Uri u;
            return url != null && url.Length <= 2048 && !Regex.IsMatch(url, @"[\s""\\\x00-\x1f]") &&
                Uri.TryCreate(url,UriKind.Absolute,out u) && u.Scheme=="https" &&
                u.HostNameType==UriHostNameType.Dns && u.UserInfo.Length==0 && u.IsDefaultPort &&
                u.Host.Contains(".") && !u.IsLoopback && !Local(server,url) &&
                url.IndexOf("/managed-app/",StringComparison.OrdinalIgnoreCase)<0;
        }
        internal static string Profile(string root, string origin) {
            using(var hash = SHA256.Create()) {
                return Path.Combine(root,"Profiles",BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(origin))).Replace("-","").Substring(0,32));
            }
        }
        internal static string Load(string root) {
            var path = Path.Combine(root, "server.txt");
            if (!File.Exists(path)) return Default;
            try { return new FileInfo(path).Length > 256 ? null : Server(File.ReadAllText(path)); }
            catch (Exception) { return null; }
        }
        internal static void Save(string root, string origin) {
            if (origin == null || Server(origin) != origin) throw new ArgumentException();
            Directory.CreateDirectory(root);
            var path = Path.Combine(root,"server.txt");
            var tmp = Path.Combine(root,Guid.NewGuid().ToString("N")+".tmp");
            try {
                File.WriteAllText(tmp,origin,Encoding.ASCII);
                if (File.Exists(path)) File.Replace(tmp,path,null); else File.Move(tmp,path);
            } finally { if (File.Exists(tmp)) File.Delete(tmp); }
        }
    }
}
