// Rasterize the project's cove-mark.svg geometry for the native shell.
using System;
using System.IO;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Imaging;
class Mark {
    static void Main(string[] args) {
        var sizes=new[]{16,24,32,48,64,128,256};
        using(var w=new BinaryWriter(File.Create(args[0]))) {
            w.Write((short)0);w.Write((short)1);w.Write((short)sizes.Length);
            int offset=6+sizes.Length*16;
            var images=new byte[sizes.Length][];
            for(int i=0;i<sizes.Length;i++) {
                int size=sizes[i];
                using(var bmp=new Bitmap(size,size))
                using(var g=Graphics.FromImage(bmp))
                using(var shape=new GraphicsPath())
                using(var brush=new SolidBrush(Color.FromArgb(186,88,56)))
                using(var p=new Pen(Color.FromArgb(255,249,235),2.8f))
                using(var m=new MemoryStream()) {
                    g.SmoothingMode=SmoothingMode.AntiAlias;g.PixelOffsetMode=PixelOffsetMode.HighQuality;
                    g.ScaleTransform(size/40f,size/40f);
                    shape.AddArc(0,0,26,26,180,90);shape.AddArc(14,0,26,26,270,90);
                    shape.AddArc(14,14,26,26,0,90);shape.AddArc(0,14,26,26,90,90);shape.CloseFigure();
                    g.FillPath(brush,shape);
                    p.StartCap=p.EndCap=LineCap.Round;p.LineJoin=LineJoin.Round;
                    g.DrawLines(p,new[]{new Point(7,25),new Point(17,10),new Point(22,18),new Point(25,14),new Point(33,26)});
                    g.DrawLines(p,new[]{new Point(13,27),new Point(18,19),new Point(24,28)});
                    g.DrawLines(p,new[]{new Point(23,24),new Point(25,22),new Point(29,28)});
                    bmp.Save(m,ImageFormat.Png);images[i]=m.ToArray();
                }
                w.Write((byte)size);w.Write((byte)size);w.Write((short)0);w.Write((short)1);w.Write((short)32);
                w.Write(images[i].Length);w.Write(offset);offset+=images[i].Length;
            }
            foreach(byte[] image in images)w.Write(image);
        }
    }
}
