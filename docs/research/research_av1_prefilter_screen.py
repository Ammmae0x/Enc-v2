import json, pathlib, subprocess, time, re
from tempfile import TemporaryDirectory
from statistics import mean

def run(cmd):
    p=subprocess.run(cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,check=True)
    return p.stdout,p.stderr
def ff(args):
    return run(['ffmpeg','-nostdin','-hide_banner','-y',*args])
def packet(path):
    s,_=run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','packet=pts,size','-of','json',str(path)])
    p=json.loads(s)['packets'];return sum(int(x['size']) for x in p),sorted(int(x['pts']) for x in p)
def quality(src,path,root):
    ps=root/'psnr.log';ss=root/'ssim.log'
    _,stderr=ff(['-v','info','-threads','1','-i',str(path),'-threads','1','-i',str(src),'-filter_complex_threads','1','-filter_complex',f'[0:v]setpts=PTS-STARTPTS,format=yuv420p10le[d];[1:v]setpts=PTS-STARTPTS,format=yuv420p10le[r];[d][r]psnr=stats_file={ps}:shortest=1','-an','-f','null','-'])
    _,stderr2=ff(['-v','info','-threads','1','-i',str(path),'-threads','1','-i',str(src),'-filter_complex_threads','1','-filter_complex',f'[0:v]setpts=PTS-STARTPTS,format=yuv420p10le[d];[1:v]setpts=PTS-STARTPTS,format=yuv420p10le[r];[d][r]ssim=stats_file={ss}:shortest=1','-an','-f','null','-'])
    def rows(p,k):return [float(re.search(k+r':([^ ]+)',l).group(1)) for l in p.read_text().splitlines()]
    psnr=rows(ps,'psnr_y');ssim=rows(ss,'All')
    return {'frames':len(psnr),'mean_y_psnr':round(mean(psnr),5),'min_y_psnr':round(min(psnr),5),'mean_ssim':round(mean(ssim),6),'min_ssim':round(min(ssim),6),'psnr':psnr,'ssim':ssim}
filters={'motion_noise':'testsrc2=s=1280x720:r=25:d=4,noise=alls=12:allf=t+u:all_seed=42','dark_gradient':'gradients=s=1280x720:r=25:d=4:c0=0x101020:c1=0x3c3750:x0=0:y0=0:x1=1279:y1=719:seed=42:speed=0.02,format=yuv420p,noise=alls=4:allf=t+u:all_seed=42'}
with TemporaryDirectory(prefix='enc-av1-filter-screen-') as temp:
    root=pathlib.Path(temp)
    for name,source in filters.items():
        src=root/(name+'.mkv')
        ff(['-v','error','-filter_threads','1','-f','lavfi','-i',source,'-frames:v','100','-c:v','ffv1','-level','3','-threads','1','-pix_fmt','yuv420p10le','-color_primaries','bt709','-color_trc','bt709','-colorspace','bt709','-color_range','tv',str(src)])
        out={}
        for label,codec,crf,denoise in [('x265_q26', 'libx265',26,True),('av1_q40_raw','libsvtav1',40,False),('av1_q40_denoise','libsvtav1',40,True),('av1_q36_denoise','libsvtav1',36,True)]:
            p=root/(name+'-'+label+'.mkv'); args=['-v','error','-threads','1','-i',str(src),'-an','-filter_threads','1']
            if denoise:args+=['-vf','hqdn3d=1.2:1.2:4:4']
            args+=['-pix_fmt','yuv420p10le','-c:v',codec,'-crf',str(crf),'-g','100','-threads','2']
            if codec=='libx265':args+=['-preset','fast','-x265-params','pools=2:frame-threads=1:rc-lookahead=14:aq-mode=2:no-sao=1:deblock=-1,-1:strong-intra-smoothing=0:log-level=error']
            else:args+=['-preset','6','-svtav1-params','lp=1']
            start=time.perf_counter()
            try:
                ff(args+[str(p)])
                elapsed=time.perf_counter()-start
                size,pts=packet(p);q=quality(src,p,root)
                out[label]={'file_bytes':p.stat().st_size,'packet_bytes':size,'pts':pts,'elapsed_s':round(elapsed,3),**q}
                print(json.dumps({'source':name,'candidate':label,'file_bytes':p.stat().st_size,'packet_bytes':size,'elapsed_s':round(elapsed,3),'frames':q['frames'],'y_psnr':q['mean_y_psnr'],'min_y_psnr':q['min_y_psnr'],'ssim':q['mean_ssim'],'min_ssim':q['min_ssim']}),flush=True)
            except subprocess.CalledProcessError as e:
                print(json.dumps({'source':name,'candidate':label,'error':e.stderr[-900:]}),flush=True)
        if 'x265_q26' in out:
            ref=out['x265_q26']
            for label,c in out.items():
                if label=='x265_q26':continue
                print(json.dumps({'source':name,'compared':label,'size_pct':round(100*(c['file_bytes']/ref['file_bytes']-1),2),'pts_exact':ref['pts']==c['pts'],'neg_y_1s':sum(mean(c['psnr'][i:i+25])-mean(ref['psnr'][i:i+25])<0 for i in range(0,100,25)),'neg_ssim_1s':sum(mean(c['ssim'][i:i+25])-mean(ref['ssim'][i:i+25])<0 for i in range(0,100,25)),'mean_y_delta':round(c['mean_y_psnr']-ref['mean_y_psnr'],5),'mean_ssim_delta':round(c['mean_ssim']-ref['mean_ssim'],6)}),flush=True)

