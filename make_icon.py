"""Draws icon.png: a recording in front of a slide, as on the first screen of the window. Used by the build."""
from PIL import Image, ImageDraw

SIZE = 1024
icon = Image.new("RGBA", (SIZE, SIZE))
draw = ImageDraw.Draw(icon)
draw.rounded_rectangle((60, 60, 964, 964), 200, fill="#e8eff0")
draw.rounded_rectangle((150, 250, 700, 560), 36, fill="#f2b233")  # the slide
for top, left in ((325, 320), (395, 230), (465, 380)):
    draw.rectangle((left, top, 620, top + 30), fill="#14282f")
draw.rounded_rectangle((294, 416, 894, 766), 56, fill="#e8eff0")
draw.rounded_rectangle((314, 436, 874, 746), 36, fill="#0c6670")  # the recording
draw.polygon(((545, 505), (545, 677), (690, 591)), fill="#ffffff")
icon.save("icon.png")
