using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Diagnostics;

namespace CoveDesktop {
    internal enum LocalOp { None, Source, Preview, Check }

    // Hold each component open, without delete sharing, throughout native review.
    // No content reads during review. Only the fixed entry file is ever read.
    internal sealed class LocalProject : IDisposable {
        [StructLayout(LayoutKind.Sequential)] struct Info {
            internal uint attrs;internal System.Runtime.InteropServices.ComTypes.FILETIME created,access,modified;
            internal uint volume,high,size,links,idHigh,id;
        }
        [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
        static extern SafeFileHandle CreateFile(string path,uint access,uint share,IntPtr sa,uint disposition,uint flags,IntPtr template);
        [DllImport("kernel32.dll",SetLastError=true)]static extern bool GetFileInformationByHandle(SafeFileHandle handle,out Info info);
        [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
        static extern uint GetFinalPathNameByHandle(SafeFileHandle handle,StringBuilder buffer,uint length,uint flags);
        [DllImport("kernel32.dll",CharSet=CharSet.Unicode)]
        static extern uint QueryDosDevice(string drive,StringBuilder output,int count);

        readonly List<SafeFileHandle> pins=new List<SafeFileHandle>();
        readonly LocalOp operation;
        readonly string path,description;
#if QA
        long issued=Stopwatch.GetTimestamp();
        internal void ExpireForTest(){issued-=61L*Stopwatch.Frequency;}
#else
        readonly long issued=Stopwatch.GetTimestamp();
#endif
        readonly Info original;
        readonly int epoch;
        int consumed;
        internal string Review {get{return description;}}
        internal string Entry {get{return path;}}
        const uint Dir=16,Unsafe=0x400|0x1000|0x40000|0x400000; // reparse, offline, recall
        static void Require(bool ok){if(!ok)throw new InvalidDataException("Choose an ordinary local folder with one regular UTF-8 index.html (1 byte to 256 KiB). Linked, cloud-only, protected or changing files are blocked.");}
        static Info Inspect(SafeFileHandle h,string expected,bool folder){
            if(h.IsInvalid)throw new IOException("Cannot lock the selected folder or index.html. Check permissions, file name and open writers.");
            var s=new StringBuilder(512);
            uint n=GetFinalPathNameByHandle(h,s,512,0);
            Require(n>0&&n<512&&String.Equals(s.ToString(),@"\\?\"+expected,StringComparison.Ordinal));
            Info i;Require(GetFileInformationByHandle(h,out i));
            Require((i.attrs&Unsafe)==0&&((i.attrs&Dir)!=0)==folder);
            if(!folder)Require(i.links==1&&i.high==0&&i.size>0&&i.size<=262144);
            return i;
        }
        static SafeFileHandle Handle(string path,bool folder,bool read){
            return CreateFile(path,read?0x80000000u:0x80u,folder?3u:1u,IntPtr.Zero,3,0x00200000u|0x02000000u,IntPtr.Zero);
        }
        internal LocalProject(string directory,LocalOp op,int context){
            Require(op==LocalOp.Source||op==LocalOp.Preview||op==LocalOp.Check);
            Require(directory!=null&&directory.Length<232&&Regex.IsMatch(directory,@"\A[A-Z]:\\[a-zA-Z0-9 _().\\-]+\z"));
            Require(Path.GetFullPath(directory)==directory);
            var drive=directory.Substring(0,3);var device=new StringBuilder(512);
            Require(QueryDosDevice(drive.Substring(0,2),device,512)>0&&Regex.IsMatch(device.ToString(),@"\A\\Device\\HarddiskVolume[0-9]+\z"));
            Require(new DriveInfo(drive).DriveType==DriveType.Fixed);
            foreach(string name in directory.Substring(3).Split('\\')){
                Require(name.Length>0&&name==name.Trim()&&!name.EndsWith(".")&&!name.StartsWith(".")&&
                    !Regex.IsMatch(name,@"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)",RegexOptions.IgnoreCase));
            }
            foreach(var reserved in new[]{Environment.SpecialFolder.Windows,Environment.SpecialFolder.ProgramFiles,Environment.SpecialFolder.ProgramFilesX86}){
                string r=Environment.GetFolderPath(reserved);
                if(r.Length>0)Require(!(directory+"\\").StartsWith(r+"\\",StringComparison.OrdinalIgnoreCase));
            }
            foreach(var reserved in new[]{Environment.SpecialFolder.LocalApplicationData,Environment.SpecialFolder.ApplicationData}){
                string r=Environment.GetFolderPath(reserved);
                if(r.Length>0&&(directory+"\\").StartsWith(r+"\\",StringComparison.OrdinalIgnoreCase))
                    Require((directory+"\\").StartsWith(Path.Combine(r,"Temp")+"\\",StringComparison.OrdinalIgnoreCase));
            }
            path=Path.Combine(directory,"index.html");operation=op;epoch=context;
            try{
                string component=drive;
                foreach(string name in directory.Substring(3).Split('\\')){
                    component=Path.Combine(component,name);
                    var h=Handle(component,true,false);pins.Add(h);Inspect(h,component,true);
                }
                // Metadata-only opens do not participate in Windows share checks.
                // Acquire the read lock now, but read zero bytes until approved.
                var file=Handle(path,false,true);pins.Add(file);original=Inspect(file,path,false);
                description=Describe();
            }catch{Dispose();throw;}
        }
        string Describe(){
            var t=new StringBuilder("Target: This PC (Windows)   |   One use within 60 seconds\r\nRead only: ");
            t.AppendLine(path).AppendLine("Size: "+original.size+" bytes   |   Results stay on this device.");
            if(operation==LocalOp.Check){
                t.AppendLine("Run four static HTML checks. No project scripts or test suites execute.");
                t.AppendLine("Working directory: "+Environment.SystemDirectory);
                t.AppendLine("Each check receives index.html via stdin in a temporary low-privilege AppContainer. No network capabilities. 3 seconds each.");
                for(int i=0;i<LocalCheck.Markers.Length;i++)t.AppendLine(LocalCheck.Command(i));
            }else{
                t.AppendLine(operation==LocalOp.Source?"Open in Cove's read-only project viewer.":"Open a static layout in Cove's isolated preview. Scripts, styles, attributes and assets are omitted.");
                t.AppendLine("No command, arguments or working directory.");
            }
            return t.ToString();
        }
        internal byte[] Consume(LocalOp op,int context,string reviewed){
            if(Interlocked.Exchange(ref consumed,1)!=0||op!=operation||context!=epoch||reviewed!=description||Describe()!=reviewed||
               Stopwatch.GetTimestamp()-issued>=60L*Stopwatch.Frequency||pins.Count==0)
                throw new InvalidOperationException("Review expired or changed. Start a new local request.");
            using(var h=pins[pins.Count-1]){
                Info now=Inspect(h,path,false);
                Require(now.volume==original.volume&&now.id==original.id&&now.idHigh==original.idHigh&&now.size==original.size&&
                    now.modified.dwHighDateTime==original.modified.dwHighDateTime&&now.modified.dwLowDateTime==original.modified.dwLowDateTime);
                var bytes=new byte[now.size];
                using(var f=new FileStream(h,FileAccess.Read)){
                    int i=0;while(i<bytes.Length){int count=f.Read(bytes,i,bytes.Length-i);Require(count>0);i+=count;}
                    Require(f.ReadByte()==-1);
                }
                Require(new UTF8Encoding(false,true).GetString(bytes).IndexOf('\0')<0);
                return bytes;
            }
        }
        public void Dispose(){Interlocked.Exchange(ref consumed,1);foreach(var h in pins)h.Dispose();pins.Clear();}
    }
}
