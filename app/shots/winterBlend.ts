/* Dev-only (shots/media-composer.tsx): the drawn picture the made-up coffee roaster posts with, a bag of Winter Blend
   and a cup on a wooden table, as one SVG, so every render shows a real-looking product picture. */

const bean = (x: number, y: number, turn: number) =>
  `<g transform='translate(${x} ${y}) rotate(${turn})'><ellipse rx='11' ry='7.5' fill='#3a2214'/><path d='M-9 0 Q0 -3 9 0' stroke='#1d100a' stroke-width='1.6' fill='none'/></g>`;

const SVG = `<svg xmlns='http://www.w3.org/2000/svg' width='1200' height='628' viewBox='0 0 1042 546'>
<defs>
<linearGradient id='wall' x1='0' y1='0' x2='0' y2='1'><stop offset='0' stop-color='#ebe2d0'/><stop offset='1' stop-color='#d8c7a6'/></linearGradient>
<linearGradient id='table' x1='0' y1='0' x2='0' y2='1'><stop offset='0' stop-color='#a8825a'/><stop offset='1' stop-color='#75502f'/></linearGradient>
<linearGradient id='bag' x1='0' y1='0' x2='1' y2='0'><stop offset='0' stop-color='#25664a'/><stop offset='.7' stop-color='#17442f'/><stop offset='1' stop-color='#0e2f20'/></linearGradient>
<linearGradient id='cup' x1='0' y1='0' x2='1' y2='0'><stop offset='0' stop-color='#f3ece0'/><stop offset='1' stop-color='#d9cdb8'/></linearGradient>
<filter id='soft'><feGaussianBlur stdDeviation='6'/></filter>
</defs>
<rect width='1042' height='546' fill='url(#wall)'/>
<g fill='#f2c94c' opacity='.28' filter='url(#soft)'><circle cx='877' cy='42' r='30'/><circle cx='999' cy='25' r='22'/><circle cx='945' cy='93' r='20'/><circle cx='972' cy='161' r='16'/><circle cx='832' cy='111' r='14'/></g>
<rect y='362' width='1042' height='184' fill='url(#table)'/>
<g stroke='#5f3f25' stroke-width='1.5' opacity='.45'><path d='M0 402H1042'/><path d='M0 446H1042'/><path d='M0 496H1042'/></g>
<ellipse cx='348' cy='396' rx='150' ry='13' fill='#2b1a0e' opacity='.3' filter='url(#soft)'/>
<rect x='235' y='110' width='227' height='283' rx='13' fill='url(#bag)'/>
<path d='M235 123a13 13 0 0 1 13-13h201a13 13 0 0 1 13 13v25H235z' fill='#0c2a1c' opacity='.55'/>
<path d='M248 125H449' stroke='#7fb59a' stroke-width='1.2' stroke-dasharray='5 4' opacity='.7'/>
<rect x='266' y='185' width='165' height='160' rx='4' fill='#efe6d0'/>
<rect x='272' y='191' width='153' height='148' rx='2' fill='none' stroke='#a99d7e' stroke-width='1'/>
<g text-anchor='middle' fill='#1f4a35' font-family='Georgia, "Times New Roman", serif'>
<text x='348' y='218' font-size='12' letter-spacing='3.4'>FERNHILL</text>
<text x='348' y='233' font-size='7' letter-spacing='1.8' fill='#6b6750'>COFFEE ROASTERS</text>
<path d='M300 245H396' stroke='#a99d7e' stroke-width='1'/>
<text x='348' y='279' font-size='37' font-style='italic'>Winter</text>
<text x='348' y='312' font-size='37' font-style='italic'>Blend</text>
<text x='348' y='331' font-size='7' letter-spacing='1.6' fill='#6b6750'>CHOCOLATE · HAZELNUT</text>
</g>
<g fill='none' stroke='#ffffff' stroke-width='9' stroke-linecap='round' opacity='.3' filter='url(#soft)'><path d='M650 250C628 220 676 200 652 160'/><path d='M690 240C668 210 716 190 692 150'/></g>
<ellipse cx='668' cy='410' rx='142' ry='20' fill='#2b1a0e' opacity='.28' filter='url(#soft)'/>
<ellipse cx='668' cy='402' rx='131' ry='25' fill='#ece4d4'/>
<ellipse cx='668' cy='397' rx='84' ry='14' fill='#d9cfbb'/>
<path d='M752 300C806 296 808 372 748 376' stroke='#e6dcc9' stroke-width='13' fill='none' stroke-linecap='round'/>
<path d='M584 273C584 350 612 406 670 406C730 406 757 350 757 273Z' fill='url(#cup)'/>
<ellipse cx='670' cy='273' rx='87' ry='20' fill='#f6f0e5'/>
<ellipse cx='669' cy='277' rx='73' ry='14' fill='#2b1710'/>
<ellipse cx='655' cy='274' rx='30' ry='4.5' fill='#6a3f26' opacity='.55'/>
<path d='M772 433L892 418' stroke='#8d4c2b' stroke-width='9' stroke-linecap='round'/>
${bean(517, 448, 28)}${bean(557, 470, -24)}${bean(594, 443, 62)}${bean(487, 491, -8)}${bean(748, 461, 38)}${bean(784, 455, -30)}${bean(844, 473, 50)}${bean(803, 495, -20)}${bean(877, 504, 16)}
</svg>`;

export const WINTER_BLEND_PICTURE = `data:image/svg+xml;utf8,${encodeURIComponent(SVG)}`;
