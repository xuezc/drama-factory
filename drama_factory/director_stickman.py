from PIL import Image, ImageDraw
from pathlib import Path
import json

class DirectorStickman:
    @staticmethod
    def draw_from_json(config: dict, output_path: str):
        im = Image.new('RGB', (1312, 736), (255, 255, 255))
        d = ImageDraw.Draw(im)
        
        # 简单画一条地平线
        hy = config.get("horizon_y", 400)
        d.line([0, hy, 1312, hy], fill=(200, 200, 200), width=2)
        
        chars = config.get("characters", [])
        for c in chars:
            name = c.get("name", "Unknown")
            pos = c.get("head_pos", [100, 100])
            scale = c.get("scale", 1.0)
            
            hx, hy_ = pos
            r = int(50 * scale)
            
            # 画头
            d.ellipse([hx-r, hy_-r, hx+r, hy_+r], outline=(0, 0, 0), width=4)
            d.text((hx-r, hy_-r-20), name, fill=(255, 0, 0))
            
            # 拿到关节 (若没有就默认画站立)
            pts = c.get("pose_points", {})
            head = pts.get("head", [hx, hy_])
            chest = pts.get("chest", [hx, hy_ + int(80*scale)])
            pelvis = pts.get("pelvis", [hx, hy_ + int(180*scale)])
            lk = pts.get("left_knee", [hx - int(40*scale), hy_ + int(280*scale)])
            rk = pts.get("right_knee", [hx + int(40*scale), hy_ + int(280*scale)])
            lf = pts.get("left_foot", [hx - int(50*scale), hy_ + int(380*scale)])
            rf = pts.get("right_foot", [hx + int(50*scale), hy_ + int(380*scale)])
            lh = pts.get("left_hand", [hx - int(60*scale), hy_ + int(150*scale)])
            rh = pts.get("right_hand", [hx + int(60*scale), hy_ + int(150*scale)])
            
            # 连线
            d.line([tuple(head), tuple(chest)], fill=(0,0,0), width=6)
            d.line([tuple(chest), tuple(pelvis)], fill=(0,0,0), width=6)
            d.line([tuple(chest), tuple(lh)], fill=(0,0,0), width=4)
            d.line([tuple(chest), tuple(rh)], fill=(0,0,0), width=4)
            d.line([tuple(pelvis), tuple(lk)], fill=(0,0,0), width=6)
            d.line([tuple(pelvis), tuple(rk)], fill=(0,0,0), width=6)
            d.line([tuple(lk), tuple(lf)], fill=(0,0,0), width=6)
            d.line([tuple(rk), tuple(rf)], fill=(0,0,0), width=6)
            
        arrow = config.get("motion_arrow")
        if arrow:
            fr = tuple(arrow["from"])
            to = tuple(arrow["to"])
            d.line([fr, to], fill=(255, 0, 0), width=4)
            d.ellipse([to[0]-5, to[1]-5, to[0]+5, to[1]+5], fill=(255, 0, 0))
            if "label" in arrow:
                d.text(( (fr[0]+to[0])//2, (fr[1]+to[1])//2 - 20 ), arrow["label"], fill=(255,0,0))
                
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        im.save(output_path, quality=95)
        return output_path
