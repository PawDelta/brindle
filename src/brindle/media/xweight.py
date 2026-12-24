"""How X weighs a post: a port of twitter-text 3.1.0's parseTweet (v3 config).

Derived from twitter-text, Copyright 2018 Twitter, Inc., licensed under the Apache License, Version 2.0
(http://www.apache.org/licenses/LICENSE-2.0). The app counts with the package itself
(app/src/media/emoji/count.ts); this keeps the engine's limit check to the same rules:

- the text is NFC-normalized, then a URL anywhere in it weighs 23 however long it is (the extraction rules,
  top-level domains and path characters are the package's own), an emoji weighs 2, and any other code point
  weighs 1 inside U+0000-U+10FF, U+2000-U+200D, U+2010-U+201F and U+2032-U+2037, and 2 elsewhere;
- the package spots emoji with twemoji-parser 11.0.2 (MIT, Copyright Twitter Inc.). Its pattern is carried over
  below as it ships and run over the text as UTF-16 units, the way the package runs it, so an emoji inside a
  longer grapheme, a lone skin tone or variation selector, and an emoji newer than that data (which the pattern
  half-matches) weigh here exactly what they weigh in the app.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from brindle.media import twemoji

URL_WEIGHT = 23
MAX_URL_LENGTH = 4096
MAX_TCO_SLUG_LENGTH = 40

_INVALID = "￾﻿￿"
_DIRECTIONAL = "‪-‮؜‎‏⁦⁧⁨⁩"
_PUNCT = r"\!'#%&'\(\)*\+,\\\-\.\/:;<=>\?@\[\]\^_{|}~\$"
_SPACES = "\x09-\x0d\x20\x85\xa0 ᠎ -     　"
_LATIN = ("\xc0-\xd6\xd8-\xf6\xf8-\xffĀ-ɏɓɔɖɗəɛɣɨɯɲʉ"
          "ʋʻ̀-ͯḀ-ỿ")
_CYRILLIC = "Ѐ-ӿ"

_CCTLD = (
    "한국|香港|澳門|新加坡|台灣|台湾|中國|中国|გე|ລາວ|ไทย|ලංකා|ഭാരതം|ಭಾರತ|భారత్|சிங்கப்பூர்|இலங்கை|இந்தியா|ଭାରତ|"
    "ભારત|ਭਾਰਤ|ভাৰত|ভারত|বাংলা|भारोत|भारतम्|भारत|ڀارت|پاکستان|موريتانيا|مليسيا|مصر|قطر|فلسطين|عمان|"
    "عراق|سورية|سودان|تونس|بھارت|بارت|ایران|امارات|المغرب|السعودية|الجزائر|البحرين|الاردن|հայ|қаз|"
    "укр|срб|рф|мон|мкд|ею|бел|бг|ευ|ελ|zw|zm|za|yt|ye|ws|wf|vu|vn|vi|vg|ve|vc|va|uz|uy|us|um|uk|"
    "ug|ua|tz|tw|tv|tt|tr|tp|to|tn|tm|tl|tk|tj|th|tg|tf|td|tc|sz|sy|sx|sv|su|st|ss|sr|so|sn|sm|sl|"
    "sk|sj|si|sh|sg|se|sd|sc|sb|sa|rw|ru|rs|ro|re|qa|py|pw|pt|ps|pr|pn|pm|pl|pk|ph|pg|pf|pe|pa|om|"
    "nz|nu|nr|np|no|nl|ni|ng|nf|ne|nc|na|mz|my|mx|mw|mv|mu|mt|ms|mr|mq|mp|mo|mn|mm|ml|mk|mh|mg|mf|"
    "me|md|mc|ma|ly|lv|lu|lt|ls|lr|lk|li|lc|lb|la|kz|ky|kw|kr|kp|kn|km|ki|kh|kg|ke|jp|jo|jm|je|it|"
    "is|ir|iq|io|in|im|il|ie|id|hu|ht|hr|hn|hm|hk|gy|gw|gu|gt|gs|gr|gq|gp|gn|gm|gl|gi|gh|gg|gf|ge|"
    "gd|gb|ga|fr|fo|fm|fk|fj|fi|eu|et|es|er|eh|eg|ee|ec|dz|do|dm|dk|dj|de|cz|cy|cx|cw|cv|cu|cr|co|"
    "cn|cm|cl|ck|ci|ch|cg|cf|cd|cc|ca|bz|by|bw|bv|bt|bs|br|bq|bo|bn|bm|bl|bj|bi|bh|bg|bf|be|bd|bb|"
    "ba|az|ax|aw|au|at|as|ar|aq|ao|an|am|al|ai|ag|af|ae|ad|ac"
)

_GTLD = (
    "삼성|닷컴|닷넷|香格里拉|餐厅|食品|飞利浦|電訊盈科|集团|通販|购物|谷歌|诺基亚|联通|网络|网站|网店|网址|组织机构|移动|珠宝|点看|游戏|淡马锡|机构|書籍|时尚|新闻|"
    "政府|政务|招聘|手表|手机|我爱你|慈善|微博|广东|工行|家電|娱乐|天主教|大拿|大众汽车|在线|嘉里大酒店|嘉里|商标|商店|商城|公益|公司|八卦|健康|信息|佛山|企业|"
    "中文网|中信|世界|ポイント|ファッション|セール|ストア|コム|グーグル|クラウド|みんな|คอม|संगठन|नेट|कॉम|همراه|موقع|موبايلي|كوم|"
    "كاثوليك|عرب|شبكة|بيتك|بازار|العليان|ارامكو|اتصالات|ابوظبي|קום|сайт|рус|орг|онлайн|москва|ком|"
    "католик|дети|zuerich|zone|zippo|zip|zero|zara|zappos|yun|youtube|you|yokohama|yoga|yodobashi|"
    "yandex|yamaxun|yahoo|yachts|xyz|xxx|xperia|xin|xihuan|xfinity|xerox|xbox|wtf|wtc|wow|world|"
    "works|work|woodside|wolterskluwer|wme|winners|wine|windows|win|williamhill|wiki|wien|whoswho|"
    "weir|weibo|wedding|wed|website|weber|webcam|weatherchannel|weather|watches|watch|warman|"
    "wanggou|wang|walter|walmart|wales|vuelos|voyage|voto|voting|vote|volvo|volkswagen|vodka|"
    "vlaanderen|vivo|viva|vistaprint|vista|vision|visa|virgin|vip|vin|villas|viking|vig|video|"
    "viajes|vet|versicherung|vermögensberatung|vermögensberater|verisign|ventures|vegas|vanguard|"
    "vana|vacations|ups|uol|uno|university|unicom|uconnect|ubs|ubank|tvs|tushu|tunes|tui|tube|trv|"
    "trust|travelersinsurance|travelers|travelchannel|travel|training|trading|trade|toys|toyota|"
    "town|tours|total|toshiba|toray|top|tools|tokyo|today|tmall|tkmaxx|tjx|tjmaxx|tirol|tires|tips|"
    "tiffany|tienda|tickets|tiaa|theatre|theater|thd|teva|tennis|temasek|telefonica|telecity|tel|"
    "technology|tech|team|tdk|tci|taxi|tax|tattoo|tatar|tatamotors|target|taobao|talk|taipei|tab|"
    "systems|symantec|sydney|swiss|swiftcover|swatch|suzuki|surgery|surf|support|supply|supplies|"
    "sucks|style|study|studio|stream|store|storage|stockholm|stcgroup|stc|statoil|statefarm|"
    "statebank|starhub|star|staples|stada|srt|srl|spreadbetting|spot|sport|spiegel|space|soy|sony|"
    "song|solutions|solar|sohu|software|softbank|social|soccer|sncf|smile|smart|sling|skype|sky|"
    "skin|ski|site|singles|sina|silk|shriram|showtime|show|shouji|shopping|shop|shoes|shiksha|shia|"
    "shell|shaw|sharp|shangrila|sfr|sexy|sex|sew|seven|ses|services|sener|select|seek|security|"
    "secure|seat|search|scot|scor|scjohnson|science|schwarz|schule|school|scholarships|schmidt|"
    "schaeffler|scb|sca|sbs|sbi|saxo|save|sas|sarl|sapo|sap|sanofi|sandvikcoromant|sandvik|samsung|"
    "samsclub|salon|sale|sakura|safety|safe|saarland|ryukyu|rwe|run|ruhr|rugby|rsvp|room|rogers|"
    "rodeo|rocks|rocher|rmit|rip|rio|ril|rightathome|ricoh|richardli|rich|rexroth|reviews|review|"
    "restaurant|rest|republican|report|repair|rentals|rent|ren|reliance|reit|reisen|reise|rehab|"
    "redumbrella|redstone|red|recipes|realty|realtor|realestate|read|raid|radio|racing|qvc|quest|"
    "quebec|qpon|pwc|pub|prudential|pru|protection|property|properties|promo|progressive|prof|"
    "productions|prod|pro|prime|press|praxi|pramerica|post|porn|politie|poker|pohl|pnc|plus|"
    "plumbing|playstation|play|place|pizza|pioneer|pink|ping|pin|pid|pictures|pictet|pics|piaget|"
    "physio|photos|photography|photo|phone|philips|phd|pharmacy|pfizer|pet|pccw|pay|passagens|"
    "party|parts|partners|pars|paris|panerai|panasonic|pamperedchef|page|ovh|ott|otsuka|osaka|"
    "origins|orientexpress|organic|org|orange|oracle|open|ooo|onyourside|online|onl|ong|one|omega|"
    "ollo|oldnavy|olayangroup|olayan|okinawa|office|off|observer|obi|nyc|ntt|nrw|nra|nowtv|nowruz|"
    "now|norton|northwesternmutual|nokia|nissay|nissan|ninja|nikon|nike|nico|nhk|ngo|nfl|nexus|"
    "nextdirect|next|news|newholland|new|neustar|network|netflix|netbank|net|nec|nba|navy|natura|"
    "nationwide|name|nagoya|nadex|nab|mutuelle|mutual|museum|mtr|mtpc|mtn|msd|movistar|movie|mov|"
    "motorcycles|moto|moscow|mortgage|mormon|mopar|montblanc|monster|money|monash|mom|moi|moe|moda|"
    "mobily|mobile|mobi|mma|mls|mlb|mitsubishi|mit|mint|mini|mil|microsoft|miami|metlife|merckmsd|"
    "meo|menu|men|memorial|meme|melbourne|meet|media|med|mckinsey|mcdonalds|mcd|mba|mattel|"
    "maserati|marshalls|marriott|markets|marketing|market|map|mango|management|man|makeup|maison|"
    "maif|madrid|macys|luxury|luxe|lupin|lundbeck|ltda|ltd|lplfinancial|lpl|love|lotto|lotte|"
    "london|lol|loft|locus|locker|loans|loan|llp|llc|lixil|living|live|lipsy|link|linde|lincoln|"
    "limo|limited|lilly|like|lighting|lifestyle|lifeinsurance|life|lidl|liaison|lgbt|lexus|lego|"
    "legal|lefrak|leclerc|lease|lds|lawyer|law|latrobe|latino|lat|lasalle|lanxess|landrover|land|"
    "lancome|lancia|lancaster|lamer|lamborghini|ladbrokes|lacaixa|kyoto|kuokgroup|kred|krd|kpn|"
    "kpmg|kosher|komatsu|koeln|kiwi|kitchen|kindle|kinder|kim|kia|kfh|kerryproperties|"
    "kerrylogistics|kerryhotels|kddi|kaufen|juniper|juegos|jprs|jpmorgan|joy|jot|joburg|jobs|jnj|"
    "jmp|jll|jlc|jio|jewelry|jetzt|jeep|jcp|jcb|java|jaguar|iwc|iveco|itv|itau|istanbul|ist|"
    "ismaili|iselect|irish|ipiranga|investments|intuit|international|intel|int|insure|insurance|"
    "institute|ink|ing|info|infiniti|industries|inc|immobilien|immo|imdb|imamat|ikano|iinet|ifm|"
    "ieee|icu|ice|icbc|ibm|hyundai|hyatt|hughes|htc|hsbc|how|house|hotmail|hotels|hoteles|hot|"
    "hosting|host|hospital|horse|honeywell|honda|homesense|homes|homegoods|homedepot|holiday|"
    "holdings|hockey|hkt|hiv|hitachi|hisamitsu|hiphop|hgtv|hermes|here|helsinki|help|healthcare|"
    "health|hdfcbank|hdfc|hbo|haus|hangout|hamburg|hair|guru|guitars|guide|guge|gucci|guardian|"
    "group|grocery|gripe|green|gratis|graphics|grainger|gov|got|gop|google|goog|goodyear|goodhands|"
    "goo|golf|goldpoint|gold|godaddy|gmx|gmo|gmbh|gmail|globo|global|gle|glass|glade|giving|gives|"
    "gifts|gift|ggee|george|genting|gent|gea|gdn|gbiz|gay|garden|gap|games|game|gallup|gallo|"
    "gallery|gal|fyi|futbol|furniture|fund|fun|fujixerox|fujitsu|ftr|frontier|frontdoor|frogans|"
    "frl|fresenius|free|fox|foundation|forum|forsale|forex|ford|football|foodnetwork|food|foo|fly|"
    "flsmidth|flowers|florist|flir|flights|flickr|fitness|fit|fishing|fish|firmdale|firestone|fire|"
    "financial|finance|final|film|fido|fidelity|fiat|ferrero|ferrari|feedback|fedex|fast|fashion|"
    "farmers|farm|fans|fan|family|faith|fairwinds|fail|fage|extraspace|express|exposed|expert|"
    "exchange|everbank|events|eus|eurovision|etisalat|esurance|estate|esq|erni|ericsson|equipment|"
    "epson|epost|enterprises|engineering|engineer|energy|emerck|email|education|edu|edeka|eco|eat|"
    "earth|dvr|dvag|durban|dupont|duns|dunlop|duck|dubai|dtv|drive|download|dot|doosan|domains|"
    "doha|dog|dodge|doctor|docs|dnp|diy|dish|discover|discount|directory|direct|digital|diet|"
    "diamonds|dhl|dev|design|desi|dentist|dental|democrat|delta|deloitte|dell|delivery|degree|"
    "deals|dealer|deal|dds|dclk|day|datsun|dating|date|data|dance|dad|dabur|cyou|cymru|cuisinella|"
    "csc|cruises|cruise|crs|crown|cricket|creditunion|creditcard|credit|cpa|courses|coupons|coupon|"
    "country|corsica|coop|cool|cookingchannel|cooking|contractors|contact|consulting|construction|"
    "condos|comsec|computer|compare|company|community|commbank|comcast|com|cologne|college|coffee|"
    "codes|coach|clubmed|club|cloud|clothing|clinique|clinic|click|cleaning|claims|cityeats|city|"
    "citic|citi|citadel|cisco|circle|cipriani|church|chrysler|chrome|christmas|chloe|chintai|cheap|"
    "chat|chase|charity|channel|chanel|cfd|cfa|cern|ceo|center|ceb|cbs|cbre|cbn|cba|catholic|"
    "catering|cat|casino|cash|caseih|case|casa|cartier|cars|careers|career|care|cards|caravan|car|"
    "capitalone|capital|capetown|canon|cancerresearch|camp|camera|cam|calvinklein|call|cal|cafe|"
    "cab|bzh|buzz|buy|business|builders|build|bugatti|budapest|brussels|brother|broker|broadway|"
    "bridgestone|bradesco|box|boutique|bot|boston|bostik|bosch|boots|booking|book|boo|bond|bom|"
    "bofa|boehringer|boats|bnpparibas|bnl|bmw|bms|blue|bloomberg|blog|blockbuster|blanco|"
    "blackfriday|black|biz|bio|bingo|bing|bike|bid|bible|bharti|bet|bestbuy|best|berlin|bentley|"
    "beer|beauty|beats|bcn|bcg|bbva|bbt|bbc|bayern|bauhaus|basketball|baseball|bargains|barefoot|"
    "barclays|barclaycard|barcelona|bar|bank|band|bananarepublic|banamex|baidu|baby|azure|axa|aws|"
    "avianca|autos|auto|author|auspost|audio|audible|audi|auction|attorney|athleta|associates|asia|"
    "asda|arte|art|arpa|army|archi|aramco|arab|aquarelle|apple|app|apartments|aol|anz|anquan|"
    "android|analytics|amsterdam|amica|amfam|amex|americanfamily|americanexpress|alstom|alsace|"
    "ally|allstate|allfinanz|alipay|alibaba|alfaromeo|akdn|airtel|airforce|airbus|aigo|aig|agency|"
    "agakhan|africa|afl|afamilycompany|aetna|aero|aeg|adult|ads|adac|actor|active|aco|accountants|"
    "accountant|accenture|academy|abudhabi|abogado|able|abc|abbvie|abbott|abb|abarth|aarp|aaa|"
    "onion"
)

_AFTER_TLD = r"(?=[^0-9a-zA-Z@+-]|$)"
_GTLD_RE = "(?:(?:" + _GTLD + ")" + _AFTER_TLD + ")"
_CCTLD_RE = "(?:(?:" + _CCTLD + ")" + _AFTER_TLD + ")"
_PUNYCODE = r"(?:xn--[\-0-9a-z]+)"

_DOMAIN_CHAR = "[^" + _PUNCT + _SPACES + _INVALID + _DIRECTIONAL + "]"
_SUBDOMAIN = "(?:(?:" + _DOMAIN_CHAR + "(?:[_-]|" + _DOMAIN_CHAR + ")*)?" + _DOMAIN_CHAR + r"\.)"
_DOMAIN_NAME = "(?:(?:" + _DOMAIN_CHAR + "(?:-|" + _DOMAIN_CHAR + ")*)?" + _DOMAIN_CHAR + r"\.)"
_DOMAIN = "(?:" + _SUBDOMAIN + "*" + _DOMAIN_NAME + "(?:" + _GTLD_RE + "|" + _CCTLD_RE + "|" + _PUNYCODE + "))"

_PATH_CHAR = r"[a-z" + _CYRILLIC + r"0-9!\*';:=\+,\.\$\/%#\[\]\-–_~@\|&" + _LATIN + "]"
_BALANCED = (r"\((?:" + _PATH_CHAR + "+|(?:" + _PATH_CHAR + "*" + r"\(" + _PATH_CHAR + "+" + r"\)" + _PATH_CHAR
             + "*))" + r"\)")
_PATH_END = r"[\+\-a-z" + _CYRILLIC + r"0-9=_#\/" + _LATIN + "]|(?:" + _BALANCED + ")"
_PATH = ("(?:(?:" + _PATH_CHAR + "*(?:" + _BALANCED + _PATH_CHAR + "*)*" + _PATH_END + ")|(?:@" + _PATH_CHAR
         + r"+/))")
_QUERY_CHAR = r"[a-z0-9!?\*'@\(\);:&=\+\$\/%#\[\]\-_\.,~|]"
_QUERY_END = r"[a-z0-9\-_&=#\/]"
_PRECEDING = "(?:[^A-Za-z0-9@＠$#＃" + _INVALID + "]|[" + _DIRECTIONAL + "]|^)"

_EXTRACT_URL = re.compile(
    "((" + _PRECEDING + ")((https?:\\/\\/)?(" + _DOMAIN + ")(?::([0-9]+))?(\\/" + _PATH + "*)?(\\?" + _QUERY_CHAR + "*"
    + _QUERY_END + ")?))", re.IGNORECASE)
_ASCII_DOMAIN = re.compile(
    "(?:(?:[\\-a-z0-9" + _LATIN + "]+)\\.)+(?:" + _GTLD_RE + "|" + _CCTLD_RE + "|" + _PUNYCODE + ")", re.IGNORECASE)
_TCO_URL = re.compile(r"^https?:\/\/t\.co\/([a-z0-9]+)(?:\?" + _QUERY_CHAR + "*" + _QUERY_END + ")?", re.IGNORECASE)
_BAD_BEFORE_BARE_URL = re.compile(r"[-_.\/]$")

_LIGHT = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))

# twemoji-parser's pattern (see twemoji.py): it is written for UTF-16, so _emoji runs it over the text's UTF-16 units.
_EMOJI = twemoji.EMOJI


@dataclass(frozen=True)
class Url:
    start: int
    text: str


def _valid_url(url: str, protocol: str, domain: str) -> bool:
    try:
        ascii_domain = domain.encode("idna")
    except UnicodeError:
        return False
    if not ascii_domain:
        return False
    return len(protocol) + len(url) + len(ascii_domain) - len(domain) <= MAX_URL_LENGTH


def urls(text: str) -> list[Url]:
    """The links twitter-text finds in ``text`` (already NFC-normalized), in order."""
    if "." not in text:
        return []
    found: list[Url] = []
    for match in _EXTRACT_URL.finditer(text):
        before, url, protocol, domain, path = match.group(2), match.group(3), match.group(4), match.group(5), match.group(7)
        start = match.start(3)
        end = match.end()
        if not _valid_url(url, protocol or "https://", domain):
            continue
        if not protocol:
            if _BAD_BEFORE_BARE_URL.search(before):
                continue
            last: Url | None = None
            searched = 0
            for ascii_match in _ASCII_DOMAIN.finditer(domain):
                at = domain.find(ascii_match.group(0), searched)
                searched = at + len(ascii_match.group(0))
                last = Url(start + at, ascii_match.group(0))
                found.append(last)
            if last is None:
                continue
            if path:
                found[-1] = Url(last.start, url.replace(domain, last.text, 1))
        else:
            tco = _TCO_URL.match(url)
            if tco:
                if len(tco.group(1)) > MAX_TCO_SLUG_LENGTH:
                    continue
                url = tco.group(0)
            found.append(Url(start, url))
    return found


def _weight(ch: str) -> int:
    cp = ord(ch)
    return 1 if any(low <= cp <= high for low, high in _LIGHT) else 2


def _emoji(text: str) -> dict[int, int]:
    """Where twemoji-parser finds emoji in ``text``: start -> length, both in code points.

    The pattern is written for UTF-16 (a code point above U+FFFF is two surrogate escapes), so it runs over the
    text's UTF-16 units, as it does in the package, and its spans are mapped back to code points."""
    units: list[str] = []
    origin: dict[int, int] = {}
    for i, ch in enumerate(text):
        origin[len(units)] = i
        cp = ord(ch)
        if cp > 0xFFFF:
            cp -= 0x10000
            units.append(chr(0xD800 + (cp >> 10)))
            units.append(chr(0xDC00 + (cp & 0x3FF)))
        else:
            units.append(ch)
    origin[len(units)] = len(text)
    found: dict[int, int] = {}
    for match in _EMOJI.finditer("".join(units)):
        start, end = origin.get(match.start()), origin.get(match.end())
        if start is not None and end is not None and end > start:
            found[start] = end - start
    return found


def weigh(text: str) -> int:
    """What X counts ``text`` as, against 280."""
    text = unicodedata.normalize("NFC", text)
    links = {link.start: link.text for link in urls(text)}
    emoji = _emoji(text)
    total = 0
    i = 0
    while i < len(text):
        if i in links:
            total += URL_WEIGHT
            i += len(links[i])
        elif i in emoji:
            total += 2
            i += emoji[i]
        else:
            total += _weight(text[i])
            i += 1
    return total
