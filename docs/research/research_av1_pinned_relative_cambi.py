import argparse, sys, os, types, subprocess, json, time, hashlib
from pathlib import Path
# Import only the repository's pure proof helpers; do not start the bot.
root=Path(__file__).resolve().parents[2]
for name,path in [("bot",root/"bot"),("bot.utils",root/"bot/utils")]:
    m=types.ModuleType(name);m.__path__=[str(path)];sys.modules[name]=m
from bot.utils.av1_resolution_preview import retention_encode_argv
from bot.utils.av1_resolution_stage import retention_stage_argv,retention_framehash_argv,verify_retention_stage_hashes
from bot.utils.av1_retention_clock import parse_mp4_clock_witness,parse_mp4_packet_bytes
from bot.utils.av1_resolution_scout import retention_vmaf_argv,retention_decision,retention_stats_name
FF: Path
W: Path
def run(argv,cwd,tag):
    argv=[str(FF/argv[0]),*map(str,argv[1:])]
    start=time.monotonic()
    out=cwd/(tag+'.stdout');err=cwd/(tag+'.stderr')
    with out.open('wb') as stdout,err.open('wb') as stderr:
        proc=subprocess.Popen(argv,cwd=cwd,stdout=stdout,stderr=stderr)
        try:
            while True:
                pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
                if pid:
                    proc.returncode = os.waitstatus_to_exitcode(status)
                    break
                if time.monotonic()-start > 180:
                    raise TimeoutError(tag)
                time.sleep(.05)
        finally:
            if proc.returncode is None:
                proc.kill()
                _, status, _ = os.wait4(proc.pid, 0)
                proc.returncode = os.waitstatus_to_exitcode(status)
    elapsed=time.monotonic()-start
    if proc.returncode: raise RuntimeError(f'{tag} rc={proc.returncode} {err.read_text(errors="replace")[-1500:]}')
    return out.read_text(),{"rss_kib":usage.ru_maxrss,"seconds":round(elapsed,3)}
def probe(path,cwd):
    text,_=run(['ffprobe','-v','error','-threads','1','-protocol_whitelist','file','-select_streams','V:0','-show_frames','-show_streams','-show_format','-show_entries','frame=best_effort_timestamp,duration:stream=codec_name,width,height,pix_fmt,field_order,color_transfer,sample_aspect_ratio,color_range,chroma_location,color_space,color_primaries,time_base:stream_side_data=side_data_type,rotation,displaymatrix:format=format_name','-of','json','-i',str(path)],cwd,path.stem+'-clock')
    return parse_mp4_clock_witness(text,fps=25)
def packets(path,cwd):
    text,_=run(['ffprobe','-v','error','-threads','1','-protocol_whitelist','file','-select_streams','V:0','-show_packets','-show_entries','packet=size','-of','json','-i',str(path)],cwd,path.stem+'-packets')
    return parse_mp4_packet_bytes(text,fps=25,file_bytes=path.stat().st_size)
def clip(name,lavfi,profiles,*,input_file=None):
    cwd=W/name;cwd.mkdir(exist_ok=True)
    s=cwd/'source.mp4';stage=cwd/'stage.mp4';ref=cwd/'reference.mp4'
    opts={"fps":25,"source_profile":"h264-8bit","container":"mp4"}
    if input_file is None:
        run(['ffmpeg','-hide_banner','-v','error','-y','-f','lavfi','-i',lavfi,'-t','4','-vf','scale=1920:1080:flags=lanczos:out_color_matrix=bt709,format=yuv420p,setsar=1,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709','-an','-c:v','libx264','-preset','fast','-crf','12','-threads','2','-color_range','tv','-colorspace','bt709','-color_trc','bt709','-color_primaries','bt709','-video_track_timescale','90000',str(s)],cwd,'source')
    else:
        # Only the explicitly supplied local native 1080p25 Y4M is admitted.
        # The source's license/readme declares BT.709 8-bit 4:2:0. Carry
        # these declarations through a lossless H.264 wrapper (no resize,
        # retiming, or denoising), then independently verify every pixel.
        input_file=Path(input_file).resolve()
        run(['ffmpeg','-hide_banner','-v','error','-xerror','-n','-protocol_whitelist','file',
             '-i',str(input_file),'-t','4','-vf','format=yuv420p,setsar=1,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709',
             '-an','-c:v','libx264','-preset','fast','-qp','0','-threads','2','-color_range','tv','-colorspace','bt709','-color_trc','bt709','-color_primaries','bt709','-video_track_timescale','90000',str(s)],cwd,'source')
        for media,label in ((input_file,'raw'),(s,'wrapped')):
            run(retention_framehash_argv(media,cwd/(label+'.sha'),fps=25),cwd,label+'-hash')
        verify_retention_stage_hashes((cwd/'raw.sha').read_text(),(cwd/'wrapped.sha').read_text(),fps=25)
    run(retention_stage_argv(s,stage,0,**opts),cwd,'stage')
    for p,t,start in [(s,'source',0),(stage,'stage',None)]:
        run(retention_framehash_argv(p,cwd/(t+'.sha'),start=start,fps=25),cwd,t+'-hash')
    hashes=verify_retention_stage_hashes((cwd/'source.sha').read_text(),(cwd/'stage.sha').read_text(),fps=25)
    sprof,spts=probe(s,cwd);stprof,stpts=probe(stage,cwd)
    _,rt=run(retention_encode_argv(stage,ref,candidate=False,reference_profile='q26-la14',**opts),cwd,'reference-encode')
    rprof,rpts=probe(ref,cwd);rp=packets(ref,cwd)
    rstats=[]
    for sec in [False,True]:
        run(retention_vmaf_argv(stage,ref,secondary=sec,metric_workers=2),cwd,'ref-vmaf'+str(int(sec)))
        rstats.append((cwd/retention_stats_name(secondary=sec)).read_text())
    reports={}
    for profile in profiles:
        dest=cwd/(profile+'.mp4')
        _,ct=run(retention_encode_argv(stage,dest,candidate=True,candidate_profile=profile,reference_profile='q26-la14',**opts),cwd,profile+'-encode')
        cprof,cpts=probe(dest,cwd);cp=packets(dest,cwd)
        cstats=[]
        for sec in [False,True]:
            statsfile=cwd/retention_stats_name(candidate=True,secondary=sec)
            statsfile.unlink(missing_ok=True)
            run(retention_vmaf_argv(stage,dest,candidate=True,secondary=sec,metric_workers=2),cwd,profile+'-vmaf'+str(int(sec)))
            cstats.append(statsfile.read_text())
            (cwd/(profile+'-'+statsfile.name)).write_text(cstats[-1])
        report=retention_decision(*rstats,*cstats,original_profile=sprof,stage_profile=stprof,reference_profile=rprof,candidate_profile=cprof,source_pts=spts,stage_pts=stpts,reference_pts=rpts,candidate_pts=cpts,source_frame_hashes=tuple(h for _,h in hashes),stage_frame_hashes=tuple(h for _,h in hashes),reference_bytes=ref.stat().st_size,candidate_bytes=dest.stat().st_size,fps=25,source_profile='h264-8bit',container='mp4',reference_packet_bytes=rp,candidate_packet_bytes=cp)
        report.update(reference_bytes=ref.stat().st_size,candidate_bytes=dest.stat().st_size,reference_encode=rt,candidate_encode=ct,source_sha256=hashlib.sha256(s.read_bytes()).hexdigest(),frames_verified=len(hashes))
        print(name,profile,report['status'],report['mean_delta'],report['banding'],report['relative_banding'],report['size_status'],rt,ct,flush=True)
        reports[profile]=report
        (cwd/'report.json').write_text(json.dumps(reports,indent=2))
    return reports
def experiment(name,base_profile="q40",override_crf=None):
    cwd=W/name
    s,stage,ref=(cwd/x for x in ("source.mp4","stage.mp4","reference.mp4"))
    tag=(base_profile if override_crf is None else "q"+override_crf)+"-qmtf"
    dest=cwd/(tag+".mp4")
    opts={"fps":25,"source_profile":"h264-8bit","container":"mp4"}
    argv=retention_encode_argv(stage,dest,candidate=True,candidate_profile=base_profile,reference_profile="q26-la14",**opts)
    idx=argv.index("-svtav1-params")+1
    if override_crf is not None:
        argv[idx]=argv[idx].replace("crf=40:",f"crf={override_crf}:",1)
    argv[idx]+=":enable-qm=1:qm-min=2:qm-max=15:chroma-qm-min=8:enable-tf=2"
    _,ct=run(argv,cwd,tag+"-encode")
    cprof,cpts=probe(dest,cwd);cp=packets(dest,cwd)
    sprof,spts=probe(s,cwd);stprof,stpts=probe(stage,cwd);rprof,rpts=probe(ref,cwd);rp=packets(ref,cwd)
    hashes=verify_retention_stage_hashes((cwd/"source.sha").read_text(),(cwd/"stage.sha").read_text(),fps=25)
    rstats=[(cwd/retention_stats_name(secondary=sec)).read_text() for sec in (False,True)]
    cstats=[]
    for sec in (False,True):
        statsfile=cwd/retention_stats_name(candidate=True,secondary=sec)
        statsfile.unlink(missing_ok=True)
        run(retention_vmaf_argv(stage,dest,candidate=True,secondary=sec,metric_workers=2),cwd,tag+"-vmaf"+str(int(sec)))
        cstats.append(statsfile.read_text())
        (cwd/(tag+"-"+statsfile.name)).write_text(cstats[-1])
    report=retention_decision(*rstats,*cstats,original_profile=sprof,stage_profile=stprof,reference_profile=rprof,candidate_profile=cprof,source_pts=spts,stage_pts=stpts,reference_pts=rpts,candidate_pts=cpts,source_frame_hashes=tuple(h for _,h in hashes),stage_frame_hashes=tuple(h for _,h in hashes),reference_bytes=ref.stat().st_size,candidate_bytes=dest.stat().st_size,fps=25,source_profile="h264-8bit",container="mp4",reference_packet_bytes=rp,candidate_packet_bytes=cp)
    reports=json.loads((cwd/"report.json").read_text())
    report.update(reference_bytes=ref.stat().st_size,candidate_bytes=dest.stat().st_size,reference_encode=reports[base_profile]["reference_encode"],candidate_encode=ct,source_sha256=hashlib.sha256(s.read_bytes()).hexdigest(),frames_verified=len(hashes),experimental_svt_params=argv[idx])
    print(name,tag,report["status"],report["mean_delta"],report["banding"],report["relative_banding"],report["size_status"],ct,flush=True)
    reports[tag]=report
    (cwd/"report.json").write_text(json.dumps(reports,indent=2))
if __name__=='__main__':
    parser=argparse.ArgumentParser(description="Pinned FFmpeg authored retention experiments (Linux only), no production runtime")
    parser.add_argument("--ffmpeg-dir", type=Path, required=True, help="Directory of checksum-verified pinned ffmpeg and ffprobe")
    parser.add_argument("--output", type=Path, required=True, help="New empty output directory")
    args=parser.parse_args()
    FF=args.ffmpeg_dir.resolve()
    W=args.output.resolve()
    W.mkdir(parents=True, exist_ok=True)
    if any(W.iterdir()):
        raise SystemExit("Choose an empty output directory")
    version=subprocess.check_output([str(FF/"ffmpeg"),"-version"],text=True).splitlines()[0]
    if "n8.1.3-1018-g945159fc5b-20261130" not in version:
        raise SystemExit("Unexpected FFmpeg build")
    cpus=sorted(os.sched_getaffinity(0))
    if len(cpus)<2:
        raise SystemExit("Need two logical CPUs")
    os.sched_setaffinity(0,set(cpus[:2]))
    clip('radial_dusk','gradients=s=1920x1080:r=25:d=4:c0=0x101018:c1=0x384050:c2=0x6b5d62:n=3:x0=600:y0=520:x1=1500:y1=850:seed=401:speed=0.025:type=radial',['q43.75','q40','q38.5'])
    clip('moving_grid','testsrc2=s=1920x1080:r=25:d=4,noise=alls=3:allf=t+u:all_seed=42',['q40','q38.5'])

    experiment("radial_dusk")
    experiment("moving_grid")
    experiment("radial_dusk",override_crf="34")
    experiment("moving_grid",override_crf="40.5")
    # Independent generated seed/content, fixed candidate; no tuning on holdout.
    clip("scrolling_color_holdout","testsrc=s=1920x1080:r=25:d=4,format=yuv420p,noise=alls=2:allf=t+u:all_seed=911",["q40"])
    experiment("scrolling_color_holdout",override_crf="40.5")
