"""百版迭代（2026-12-15）：每版一个引擎能力 + 一个专属单测，逐版追加。"""
import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "app"))
import engine


def _media(mid, kind="video", dur=10.0, w=640, h=360, name=None):
    return {"id": mid, "path": f"/nonexistent/{mid}.mp4",
            "name": name or f"{mid}.mp4", "kind": kind, "duration": dur,
            "width": w, "height": h, "has_video": kind == "video",
            "has_audio": True, "video_codec": "h264", "audio_codec": "aac"}


class HundredVersions(unittest.TestCase):
    def setUp(self):
        self.p = engine.new_project("百版测试", 640, 360, 30)
        self.p["media"].append(_media("m1"))
        self.p["media"].append(_media("ma1", kind="audio", w=0, h=0))
        self.c1 = engine.add_clip(self.p, "m1", "V1", 0, 0, 4)
        self.s1 = engine.add_subtitle(self.p, "你好世界", 0, 2)

    def test_track_gaps(self):
        engine.add_clip(self.p,'m1','V1',6,0,2)
        g=engine.track_gaps(self.p)
        self.assertIn({'track':'V1','from_f':120,'to_f':180,'gap_f':60},g)

    def test_track_coverage(self):
        r=engine.track_coverage(self.p)
        self.assertEqual(r['V1']['covered_f'],120)
        self.assertEqual(r['V1']['ratio'],1.0)
        self.assertEqual(r['S1']['ratio'],0.5)

    def test_longest_clip(self):
        r=engine.longest_clip(self.p)
        self.assertEqual(r['id'],self.c1['id']); self.assertEqual(r['dur_s'],4.0)

    def test_shortest_clip(self):
        r=engine.shortest_clip(self.p)
        self.assertEqual(r['id'],self.s1['id']); self.assertEqual(r['dur_f'],60)

    def test_clip_density(self):
        r=engine.clip_density(self.p)
        self.assertEqual(r['clips'],2); self.assertEqual(r['per_minute'],30.0)
        self.assertEqual(r['avg_dur_s'],3.0)

    def test_empty_tracks(self):
        self.assertEqual(engine.empty_tracks(self.p),['V2','A1','A2','T1'])

    def test_track_end_times(self):
        r=engine.track_end_times(self.p)
        self.assertEqual(r['V1'],120); self.assertEqual(r['S1'],60); self.assertEqual(r['A1'],0)

    def test_timeline_busy_ratio(self):
        r=engine.timeline_busy_ratio(self.p)
        self.assertEqual(r['busy_f'],120); self.assertEqual(r['ratio'],1.0)

    def test_gap_list_all(self):
        engine.add_clip(self.p,'m1','V1',6,0,2)
        r=engine.gap_list_all(self.p)
        self.assertGreaterEqual(r['count'],1); self.assertEqual(r['max_gap_f'],60)

    def test_overlap_report(self):
        self.assertEqual(engine.overlap_report(self.p),[])
        self.p['tracks'][1]['clips'].append(dict(self.c1,id='cx',start_f=60))
        self.assertEqual(engine.overlap_report(self.p)[0]['overlap_f'],60)

    def test_subtitle_gaps(self):
        engine.add_subtitle(self.p,'第二句',3,1)
        r=engine.subtitle_gaps(self.p)
        self.assertEqual(r[0]['gap_f'],30)

    def test_subtitle_overlap_report(self):
        self.assertEqual(engine.subtitle_overlap_report(self.p),[])

    def test_subtitle_word_count(self):
        r=engine.subtitle_word_count(self.p)
        self.assertEqual(r,{'lines':1,'chars':4})

    def test_subtitle_reading_time(self):
        r=engine.subtitle_reading_time(self.p,cps=2)
        self.assertEqual(r['reading_s'],2.0)

    def test_title_inventory(self):
        engine.add_title(self.p,'片头',0,3)
        r=engine.title_inventory(self.p)
        self.assertEqual(r[0]['text'],'片头'); self.assertEqual(r[0]['dur_s'],3.0)

    def test_text_clip_inventory(self):
        engine.add_title(self.p,'片头',0,3)
        r=engine.text_clip_inventory(self.p)
        self.assertEqual(r,{'title':1,'subtitle':1,'dur_s':5.0})

    def test_subtitle_speaker_counts(self):
        self.s1['speaker_label']='SPEAKER_00'
        self.assertEqual(engine.subtitle_speaker_counts(self.p),{'SPEAKER_00':1})

    def test_subtitle_longest_line(self):
        engine.add_subtitle(self.p,'这是一句更长的字幕',3,2)
        r=engine.subtitle_longest_line(self.p)
        self.assertEqual(r['chars'],9)

    def test_subtitle_cps_histogram(self):
        r=engine.subtitle_cps_histogram(self.p)
        self.assertEqual(r['<=5'],1)

    def test_subtitle_coverage_ratio(self):
        r=engine.subtitle_coverage_ratio(self.p)
        self.assertEqual(r,{'covered_f':60,'ratio':0.5})

    def test_media_kind_counts(self):
        self.assertEqual(engine.media_kind_counts(self.p),{'video':1,'audio':1})

    def test_media_total_duration(self):
        r=engine.media_total_duration(self.p)
        self.assertEqual(r,{'count':2,'total_s':20.0})

    def test_media_unused(self):
        r=engine.media_unused(self.p)
        self.assertEqual([x['id'] for x in r],['ma1'])

    def test_media_usage_counts(self):
        self.assertEqual(engine.media_usage_counts(self.p),{'m1':1,'ma1':0})

    def test_media_resolution_inventory(self):
        r=engine.media_resolution_inventory(self.p)
        self.assertEqual(r,[{'id':'m1','width':640,'height':360,'orientation':'landscape'}])

    def test_media_aspect_report(self):
        r=engine.media_aspect_report(self.p)
        self.assertEqual(r[0]['aspect'],1.7778); self.assertTrue(r[0]['matches_canvas'])

    def test_media_audio_inventory(self):
        self.assertEqual(engine.media_audio_inventory(self.p),['m1','ma1'])

    def test_media_largest(self):
        r=engine.media_largest(self.p)
        self.assertEqual(r['duration_s'],10.0)

    def test_media_duplicate_names(self):
        self.assertEqual(engine.media_duplicate_names(self.p),{})
        self.p['media'].append(dict(self.p['media'][0],id='m9'))
        self.assertEqual(engine.media_duplicate_names(self.p),{'m1.mp4':['m1','m9']})

    def test_media_codec_inventory(self):
        r=engine.media_codec_inventory(self.p)
        self.assertEqual(r,{'video':{'h264':2},'audio':{'aac':2}})

    def test_track_volume_report(self):
        r=engine.track_volume_report(self.p)
        self.assertIn('V1',r); self.assertFalse(r['V1']['muted'])

    def test_muted_tracks(self):
        self.assertEqual(engine.muted_tracks(self.p),[])
        self.p['tracks'][2]['muted']=True
        self.assertEqual(engine.muted_tracks(self.p),['A1'])

    def test_audio_clip_inventory(self):
        engine.add_clip(self.p,'ma1','A1',0,0,3)
        r=engine.audio_clip_inventory(self.p)
        self.assertEqual(len(r),1); self.assertEqual(r[0]['dur_s'],3.0)

    def test_loudness_target_hint(self):
        r=engine.loudness_target_hint(self.p,platform='播客')
        self.assertEqual(r['target_lufs'],-16.0)

    def test_fade_inventory(self):
        self.assertEqual(engine.fade_inventory(self.p),[])
        self.c1['fade_in']=0.5
        self.assertEqual(engine.fade_inventory(self.p)[0]['fade_in'],0.5)

    def test_audio_coverage(self):
        engine.add_clip(self.p,'ma1','A1',0,0,2)
        r=engine.audio_coverage(self.p)
        self.assertEqual(r,{'covered_f':60,'ratio':0.5})

    def test_silent_gap_report(self):
        engine.add_clip(self.p,'ma1','A1',2,0,2)
        r=engine.silent_gap_report(self.p)
        self.assertIn({'track':'A1','from_f':0,'to_f':60,'gap_f':60},r)

    def test_volume_keyframe_inventory(self):
        self.assertEqual(engine.volume_keyframe_inventory(self.p),[])

    def test_audio_track_balance(self):
        engine.add_clip(self.p,'ma1','A1',0,0,3)
        self.assertEqual(engine.audio_track_balance(self.p),{'A1':3.0,'A2':0})

    def test_clip_volume_report(self):
        r=engine.clip_volume_report(self.p)
        self.assertEqual([x['volume'] for x in r],[0.0])

    def test_transform_inventory(self):
        self.assertEqual(engine.transform_inventory(self.p),[])
        self.c1['transform']['scale']=1.5
        self.assertEqual(len(engine.transform_inventory(self.p)),1)

    def test_keyframe_channels(self):
        engine.set_keyframe(self.p,self.c1['id'],'opacity',0,0.0)
        engine.set_keyframe(self.p,self.c1['id'],'opacity',2,1.0)
        self.assertEqual(engine.keyframe_channels(self.p),{'opacity':2})

    def test_keyframe_count_report(self):
        engine.set_keyframe(self.p,self.c1['id'],'scale',0,1.0)
        r=engine.keyframe_count_report(self.p)
        self.assertEqual(r,{'clips_with_keyframes':1,'points':1})

    def test_effect_inventory(self):
        self.assertEqual(engine.effect_inventory(self.p),[])
        self.c1['effect']={'type':'blur','amount':0.5}
        self.assertEqual(engine.effect_inventory(self.p)[0]['effect']['type'],'blur')

    def test_filter_inventory(self):
        self.assertEqual(engine.filter_inventory(self.p),[])
        self.c1['color']['saturation']=1.4
        self.assertEqual(len(engine.filter_inventory(self.p)),1)

    def test_mask_inventory(self):
        self.assertEqual(engine.mask_inventory(self.p),[])
        self.c1['mask']={'shape':'rect'}
        self.assertEqual(engine.mask_inventory(self.p)[0]['mask']['shape'],'rect')

    def test_chroma_inventory(self):
        self.assertEqual(engine.chroma_inventory(self.p),[])

    def test_transition_inventory(self):
        r=engine.transition_inventory(self.p)
        self.assertEqual(r,{'count':0,'by_type':{}})

    def test_transition_total_duration(self):
        self.p['transitions'].append({'type':'fade','duration':0.5})
        r=engine.transition_total_duration(self.p)
        self.assertEqual(r,{'count':1,'total_s':0.5})

    def test_speed_report(self):
        self.assertEqual(engine.speed_report(self.p),[])
        self.c1['speed']=2.0
        self.assertEqual(engine.speed_report(self.p)[0]['speed'],2.0)

    def test_export_estimate(self):
        r=engine.export_estimate(self.p,mbps=8)
        self.assertEqual(r['estimated_bytes'],4_000_000)

    def test_export_resolution_plan(self):
        r=engine.export_resolution_plan(self.p,long_edge=320)
        self.assertEqual((r['width'],r['height']),(320,180))

    def test_export_fps_plan(self):
        self.assertEqual(engine.export_fps_plan(self.p,fps=30)['mode'],'same')
        self.assertEqual(engine.export_fps_plan(self.p,fps=60)['mode'],'resample')

    def test_aspect_ratio_label(self):
        r=engine.aspect_ratio_label(self.p)
        self.assertEqual(r['label'],'16:9')

    def test_canvas_report(self):
        r=engine.canvas_report(self.p)
        self.assertEqual(r['pixels'],230400); self.assertEqual(r['fps'],30.0)

    def test_safe_margins(self):
        r=engine.safe_margins(self.p)
        self.assertEqual(r['margin_x'],32); self.assertEqual(r['safe_height'],324)

    def test_export_name_suggest(self):
        r=engine.export_name_suggest(self.p)
        self.assertTrue(r['filename'].endswith('.mp4'))
        self.assertIn(engine.VERSION,r['filename'])

    def test_chunk_plan(self):
        r=engine.chunk_plan(self.p)
        self.assertEqual(r['chunks'],1); self.assertFalse(r['chunked'])

    def test_proxy_plan(self):
        self.assertEqual(engine.proxy_plan(self.p),[])
        self.p['media'][0]['width']=3840; self.p['media'][0]['height']=2160
        self.assertEqual(engine.proxy_plan(self.p)[0]['proxy_height'],720)

    def test_thumbnail_plan(self):
        r=engine.thumbnail_plan(self.p,step_s=1)
        self.assertEqual(r['points'],[0.0,1.0,2.0,3.0])

    def test_snap_candidates(self):
        self.assertEqual(engine.snap_candidates(self.p),[0,60,120])

    def test_ripple_shift_plan(self):
        r=engine.ripple_shift_plan(self.p,at_f=0,delta_f=30)
        self.assertEqual(len(r),2); self.assertEqual(r[0]['to_f'],30)

    def test_split_points_suggest(self):
        self.assertEqual(engine.split_points_suggest(self.p,min_s=8),[])
        r=engine.split_points_suggest(self.p,min_s=3)
        self.assertEqual(r[0]['at_f'],60)

    def test_duplicate_clip_detection(self):
        self.assertEqual(engine.duplicate_clip_detection(self.p),[])

    def test_clip_order_report(self):
        self.assertEqual(engine.clip_order_report(self.p),[self.c1['id']])

    def test_marker_inventory(self):
        self.p['markers'].append({'at_f':90,'label':'高潮'})
        r=engine.marker_inventory(self.p)
        self.assertEqual(r,[{'at_f':90,'label':'高潮'}])

    def test_marker_gaps(self):
        self.p['markers']=[{'at_f':0},{'at_f':90},{'at_f':150}]
        self.assertEqual(engine.marker_gaps(self.p),[90,60])

    def test_compound_inventory(self):
        self.assertEqual(engine.compound_inventory(self.p),[])

    def test_multicam_inventory(self):
        self.assertEqual(engine.multicam_inventory(self.p),[])

    def test_beat_grid_plan(self):
        r=engine.beat_grid_plan(self.p,bpm=60)
        self.assertEqual(r['beats'],[0,30,60,90,120])

    def test_project_size_estimate(self):
        r=engine.project_size_estimate(self.p)
        self.assertGreater(r['bytes'],100); self.assertEqual(r['clips'],2)

    def test_history_report(self):
        r=engine.history_report(self.p)
        self.assertGreaterEqual(r['undo_depth'],1)

    def test_revision_report(self):
        r=engine.revision_report(self.p)
        self.assertEqual(r['engine'],engine.VERSION)

    def test_naming_report(self):
        self.assertTrue(engine.naming_report(self.p)['ok'])

    def test_empty_clip_report(self):
        self.assertEqual(engine.empty_clip_report(self.p),[])

    def test_out_of_bounds_report(self):
        r=engine.out_of_bounds_report(self.p)
        self.assertEqual(r['issues'],[]); self.assertEqual(r['duration_f'],120)

    def test_orphan_media_refs(self):
        self.assertEqual(engine.orphan_media_refs(self.p),[])

    def test_track_kind_counts(self):
        self.assertEqual(engine.track_kind_counts(self.p),
                         {'video':2,'audio':2,'title':1,'subtitle':1})

    def test_validation_warnings(self):
        r=engine.validation_warnings(self.p)
        self.assertEqual(r['count'],2)

    def test_project_summary_card(self):
        r=engine.project_summary_card(self.p)
        self.assertEqual(r['canvas'],'640x360'); self.assertEqual(r['clips'],2)

    def test_format_timecode(self):
        r=engine.format_timecode(self.p,seconds=3661.5)
        self.assertEqual(r['timecode'],'01:01:01.500')

    def test_parse_timecode(self):
        r=engine.parse_timecode(self.p,timecode='01:01:01.500')
        self.assertEqual(r['seconds'],3661.5)

    def test_frames_to_timecode(self):
        r=engine.frames_to_timecode(self.p,frames=90)
        self.assertEqual(r['timecode'],'00:00:03.000')

    def test_seconds_to_frames_at(self):
        r=engine.seconds_to_frames_at(self.p,seconds=2.5)
        self.assertEqual(r['frames'],75)

    def test_bpm_interval(self):
        r=engine.bpm_interval(self.p,bpm=120)
        self.assertEqual(r['beat_s'],0.5); self.assertEqual(r['beat_f'],15)

    def test_subtitle_shift_plan(self):
        r=engine.subtitle_shift_plan(self.p,delta_f=15)
        self.assertEqual(r[0]['to_f'],15)

    def test_chapter_list_from_markers(self):
        self.p['markers']=[{'at_f':60,'label':'中段'}]
        r=engine.chapter_list_from_markers(self.p)
        self.assertEqual(r[0]['at_s'],2.0); self.assertEqual(r[0]['title'],'中段')

    def test_edl_summary(self):
        r=engine.edl_summary(self.p)
        self.assertEqual(r['count'],1); self.assertIn('m1',r['lines'][0])

    def test_csv_clip_list(self):
        r=engine.csv_clip_list(self.p)
        self.assertEqual(r['rows'],2)
        self.assertTrue(r['csv'].startswith('track,clip'))

    def test_duration_label(self):
        self.assertEqual(engine.duration_label(self.p,seconds=90)['label'],'1 分 30 秒')
        self.assertEqual(engine.duration_label(self.p)['label'],'4.0 秒')

    def test_contrast_ratio(self):
        r=engine.contrast_ratio(self.p,fg='#ffffff',bg='#000000')
        self.assertEqual(r['ratio'],21.0); self.assertTrue(r['aa_normal'])

    def test_readable_font_size(self):
        r=engine.readable_font_size(self.p)
        self.assertEqual(r['subtitle_px'],16); self.assertEqual(r['title_px'],29)

    def test_touch_target_check(self):
        self.assertTrue(engine.touch_target_check(self.p,size_px=48)['ok'])
        self.assertFalse(engine.touch_target_check(self.p,size_px=32)['ok'])

    def test_shortcut_inventory(self):
        r=engine.shortcut_inventory(self.p)
        self.assertEqual(len(r['shortcuts']),8)

    def test_glass_budget_report(self):
        r=engine.glass_budget_report(self.p)
        self.assertEqual(r['glass_layers'],1); self.assertFalse(r['idle_raf'])

    def test_reduced_motion_hint(self):
        r=engine.reduced_motion_hint(self.p)
        self.assertTrue(r['respect_prefers_reduced_motion'])

    def test_caption_style_suggest(self):
        r=engine.caption_style_suggest(self.p)
        self.assertEqual(r['position'],'bottom-center')

    def test_color_safe_palette(self):
        r=engine.color_safe_palette(self.p)
        self.assertEqual(len(r['palette']),8)

    def test_loudness_caption_hint(self):
        r=engine.loudness_caption_hint(self.p)
        self.assertEqual(r['subtitle_ratio'],0.5)

    def test_insight_catalog(self):
        r=engine.insight_catalog(self.p)
        self.assertGreaterEqual(r['count'],100)
        self.assertIn('track_gaps',r['insights'])
# __APPEND__
