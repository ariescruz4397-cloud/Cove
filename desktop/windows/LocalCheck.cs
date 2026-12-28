using System;
using System.Text;
using System.IO;
using System.Threading;
using System.Threading.Tasks;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
using System.ComponentModel;

namespace CoveDesktop {
    // No script interpreter. Only Windows FIND with fixed arguments. Never pass a
    // project path or an inherited environment to a child. Input is a frozen copy.
    internal static class LocalCheck {
        internal static readonly string[] Markers={"<title", "</title>", "<body", "</body>"};
        internal static string Exe { get { return Path.Combine(Environment.SystemDirectory,"find.exe"); } }
        internal static string Command(int i){return "\""+Exe+"\" /I /C \""+Markers[i]+"\"";}
        internal sealed class Result { internal int Code; internal string Output,Error; internal bool Cancelled,TimedOut; }
        [StructLayout(LayoutKind.Sequential)] struct SA {internal int size;internal IntPtr descriptor;internal int inherit;}
        [StructLayout(LayoutKind.Sequential)] struct Startup {
            internal int cb;internal IntPtr reserved,desktop,title;
            internal int x,y,w,h,cols,rows,fill,flags;
            internal short show,reserved2;internal IntPtr reserved3,input,output,error,attributes;
        }
        [StructLayout(LayoutKind.Sequential)] struct Child {internal IntPtr process,thread; internal int pid,tid;}
        [StructLayout(LayoutKind.Sequential)] struct Limits {
            internal long processTime,jobTime; internal uint flags;
            internal UIntPtr min,max; internal uint count;internal UIntPtr affinity;internal uint priority,scheduling;
            internal ulong a,b,c,d,e,f;internal UIntPtr processMemory,jobMemory,peakProcess,peakJob;
        }
        const string K="kernel32.dll";
        [DllImport(K,SetLastError=true)] static extern bool CreatePipe(out IntPtr read,out IntPtr write,ref SA attributes,int size);
        [DllImport(K,SetLastError=true)] static extern bool SetHandleInformation(IntPtr h,int mask,int value);
        [DllImport(K)] static extern bool CloseHandle(IntPtr h);
        [DllImport(K,SetLastError=true)] static extern IntPtr CreateJobObject(IntPtr sa,IntPtr name);
        [DllImport(K,SetLastError=true)] static extern bool SetInformationJobObject(IntPtr job,int cls,ref Limits info,int size);
        [DllImport(K,SetLastError=true)] static extern bool InitializeProcThreadAttributeList(IntPtr list,int count,int flags,ref IntPtr size);
        [DllImport(K,SetLastError=true)] static extern bool UpdateProcThreadAttribute(IntPtr list,int flags,IntPtr key,IntPtr value,IntPtr length,IntPtr prior,IntPtr returned);
        [DllImport(K)] static extern void DeleteProcThreadAttributeList(IntPtr list);
        [DllImport(K,CharSet=CharSet.Unicode,SetLastError=true)] static extern bool CreateProcessW(string exe,StringBuilder cmd,IntPtr pa,IntPtr ta,bool inherit,uint flags,IntPtr env,string cwd,ref Startup start,out Child child);
        [DllImport(K,SetLastError=true)] static extern uint ResumeThread(IntPtr thread);
        [DllImport(K,SetLastError=true)] static extern uint WaitForSingleObject(IntPtr handle,uint ms);
        [DllImport(K,SetLastError=true)] static extern bool GetExitCodeProcess(IntPtr process,out int value);
        [DllImport(K,SetLastError=true)] static extern bool TerminateJobObject(IntPtr job,int exitCode);
        [DllImport("userenv.dll",CharSet=CharSet.Unicode)] static extern int CreateAppContainerProfile(string name,string display,string description,IntPtr caps,int count,out IntPtr sid);
        [DllImport("userenv.dll",CharSet=CharSet.Unicode)] static extern int DeleteAppContainerProfile(string name);
        [DllImport("advapi32.dll")] static extern IntPtr FreeSid(IntPtr sid);
        [DllImport("advapi32.dll",SetLastError=true)] static extern bool OpenProcessToken(IntPtr process,int access,out IntPtr token);
        [DllImport("advapi32.dll",SetLastError=true)] static extern bool GetTokenInformation(IntPtr token,int type,IntPtr info,int length,out int returned);
        [DllImport("advapi32.dll")] static extern bool EqualSid(IntPtr a,IntPtr b);
        static void Need(bool ok){if(!ok)throw new Win32Exception(Marshal.GetLastWin32Error());}
        static void Close(ref IntPtr h){if(h!=IntPtr.Zero){CloseHandle(h);h=IntPtr.Zero;}}
        static void Attribute(IntPtr list,int key,IntPtr address,int bytes){
            Need(UpdateProcThreadAttribute(list,0,(IntPtr)key,address,(IntPtr)bytes,IntPtr.Zero,IntPtr.Zero));
        }
        static void Verify(IntPtr process,IntPtr expected){
            IntPtr token=IntPtr.Zero,p=Marshal.AllocHGlobal(4096);
            try{
                Need(OpenProcessToken(process,8,out token));int n;
                Need(GetTokenInformation(token,29,p,4096,out n));
                if(Marshal.ReadInt32(p)!=1)throw new InvalidOperationException();
                Need(GetTokenInformation(token,30,p,4096,out n));
                if(Marshal.ReadInt32(p)!=0)throw new InvalidOperationException();
                Need(GetTokenInformation(token,31,p,4096,out n));
                if(!EqualSid(Marshal.ReadIntPtr(p),expected))throw new InvalidOperationException();
            }finally{Close(ref token);Marshal.FreeHGlobal(p);}
        }
        static FileStream Take(ref IntPtr h,FileAccess access){
            var handle=new SafeFileHandle(h,true);h=IntPtr.Zero;
            return new FileStream(handle,access,4096,false);
        }
        static string Capture(FileStream stream){
            using(stream){
                var data=new byte[1024];var text=new StringBuilder();int n;
                while((n=stream.Read(data,0,data.Length))!=0){
                    int count=Math.Min(n,1024-text.Length);
                    for(int i=0;i<count;i++)text.Append(data[i]>=32&&data[i]<127?(char)data[i]:' ');
                }
                return text.ToString().Trim();
            }
        }
#if QA
        internal static Action OnResume;
#endif
        internal static Result Run(int index,byte[] input,CancellationToken stop,int timeout){
            if(IntPtr.Size!=8 || input.Length>262144 || timeout<1 || timeout>3000)throw new InvalidOperationException();
            var clock=System.Diagnostics.Stopwatch.StartNew();
            var start=new Startup{cb=Marshal.SizeOf(typeof(Startup)),flags=0x100};
            var sa=new SA{size=Marshal.SizeOf(typeof(SA)),inherit=1};
            IntPtr job=IntPtr.Zero,sid=IntPtr.Zero,size=IntPtr.Zero,env=IntPtr.Zero;
            IntPtr stdin=IntPtr.Zero,stdout=IntPtr.Zero,stderr=IntPtr.Zero;
            var child=new Child();bool allocated=false;
            string profile="Cove.Check."+Guid.NewGuid().ToString("N");bool created=false;
            var memory=Marshal.AllocHGlobal(64);
            try{
                int status=CreateAppContainerProfile(profile,profile,"Cove temporary static check",IntPtr.Zero,0,out sid);
                if(status!=0)Marshal.ThrowExceptionForHR(status);
                created=true;
                job=CreateJobObject(IntPtr.Zero,IntPtr.Zero);Need(job!=IntPtr.Zero);
                var limits=new Limits{flags=0x2000|0x8|0x100,count=1,processMemory=(UIntPtr)(64*1024*1024)};
                Need(SetInformationJobObject(job,9,ref limits,Marshal.SizeOf(typeof(Limits))));
                Need(CreatePipe(out start.input,out stdin,ref sa,0));Need(SetHandleInformation(stdin,1,0));
                Need(CreatePipe(out stdout,out start.output,ref sa,0));Need(SetHandleInformation(stdout,1,0));
                Need(CreatePipe(out stderr,out start.error,ref sa,0));Need(SetHandleInformation(stderr,1,0));
                InitializeProcThreadAttributeList(IntPtr.Zero,4,0,ref size);
                start.attributes=Marshal.AllocHGlobal(size);
                Need(InitializeProcThreadAttributeList(start.attributes,4,0,ref size));allocated=true;
                // Security capabilities (none), explicit stdio handles, job at creation, LPAC.
                Marshal.Copy(new IntPtr[]{sid,IntPtr.Zero,IntPtr.Zero,start.input,start.output,start.error,job,(IntPtr)1},0,memory,8);
                Attribute(start.attributes,0x20009,memory,24);
                Attribute(start.attributes,0x20002,memory+24,24);
                Attribute(start.attributes,0x2000D,memory+48,8);
                Attribute(start.attributes,0x2000F,memory+56,4);
                string local=Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
                string temp=Path.Combine(local,"Packages",profile,"TempState");
                env=Marshal.StringToHGlobalUni("LOCALAPPDATA="+local+"\0SystemRoot="+Environment.GetFolderPath(Environment.SpecialFolder.Windows)+"\0TEMP="+temp+"\0TMP="+temp+"\0\0");
                stop.ThrowIfCancellationRequested();
                Need(CreateProcessW(Exe,new StringBuilder(Command(index)),IntPtr.Zero,IntPtr.Zero,true,
                    0x08080404,env,Environment.SystemDirectory,ref start,out child));
                Close(ref start.input);Close(ref start.output);Close(ref start.error);
                Verify(child.process,sid);
                var read=Take(ref stdout,FileAccess.Read);var errors=Take(ref stderr,FileAccess.Read);var write=Take(ref stdin,FileAccess.Write);
                var output=Task.Run(()=>Capture(read));var error=Task.Run(()=>Capture(errors));
                var pump=Task.Run(()=>{using(write){
#if QA
                    if(OnResume!=null)Thread.Sleep(250);
#endif
                    write.Write(input,0,input.Length);}});
                Need(ResumeThread(child.thread)!=uint.MaxValue);
#if QA
                if(OnResume!=null)OnResume();
#endif
                var result=new Result();
                for(;;){
                    if(stop.IsCancellationRequested||clock.ElapsedMilliseconds>=timeout){
                        result.Cancelled=stop.IsCancellationRequested;result.TimedOut=!result.Cancelled;
                        Need(TerminateJobObject(job,1223));Need(WaitForSingleObject(child.process,1500)==0);break;
                    }
                    uint state=WaitForSingleObject(child.process,20);
                    if(state==0)break;Need(state==258);
                }
                Need(GetExitCodeProcess(child.process,out result.Code));
                if(!Task.WaitAll(new Task[]{output,error},1500))throw new TimeoutException();
                result.Output=output.Result;result.Error=error.Result;
                try{if(!pump.Wait(1500))throw new TimeoutException();}catch(AggregateException){if(!result.Cancelled&&!result.TimedOut)throw;}
                return result;
            }finally{
                Close(ref job);Close(ref child.thread);Close(ref child.process);
                Close(ref start.input);Close(ref start.output);Close(ref start.error);
                Close(ref stdin);Close(ref stdout);Close(ref stderr);
                if(allocated)DeleteProcThreadAttributeList(start.attributes);
                Marshal.FreeHGlobal(start.attributes);Marshal.FreeHGlobal(env);Marshal.FreeHGlobal(memory);
                if(sid!=IntPtr.Zero)FreeSid(sid);
                if(created && DeleteAppContainerProfile(profile)!=0)throw new IOException("Temporary sandbox cleanup failed.");
            }
        }
    }
}
