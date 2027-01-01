CONTENT_DIRECTIONS: dict[str, dict[str, str]] = {
    "court": {
        "label": "法庭/执法纪实",
        "cover_label": "海外庭审 · 现场解读",
        "audience": "主攻法庭、执法、调解现场\uff0c兼顾奇闻异物和自动化农业/工厂",
        "guidance": "重点讲清谁说了什么、证据如何打脸、法官/警察怎么处理、这个结果为什么有争议。",
    },
    "drama": {
        "label": "短剧/剧情反转",
        "cover_label": "海外短剧 · 反转解说",
        "audience": "主攻海外短剧、剧情切片和强反转桥段",
        "guidance": "只围绕一个身份误会、复仇、背叛或反转讲\uff0c第一句话说清谁被打脸或谁暴露秘密\uff1b不要编造人物关系、结局和未出现的剧情。",
    },
    "reality": {
        "label": "真人秀/冲突观察",
        "cover_label": "海外真人 · 冲突观察",
        "audience": "主攻海外真人秀、街头实验、整蛊和人与人的冲突反应",
        "guidance": "重点呈现规则、冲突、反应和结果反差\uff0c让用户能站队评论\uff1b不确定是否摆拍时不要断言真实或剧本。",
    },
    "satisfying": {
        "label": "解压修复/工厂爽感",
        "cover_label": "解压修复 · 过程爽感",
        "audience": "主攻修复、清洁、食品加工、自动化机械和视觉解压过程",
        "guidance": "重点呈现前后反差、关键步骤和最终效果\uff0c第一句直接说“什么脏东西/破东西变成什么样”\uff1b不要夸大功效或编造材料成本。",
    },
    "curiosity": {
        "label": "世界怪事/原创图解",
        "cover_label": "世界怪事 · 原创图解",
        "audience": "主攻地理 bug、荒诞发明、奇怪规则和现实世界反直觉现象",
        "guidance": "用自制地图、图解和动画讲清一个看似不可能但真实存在的现象;必须有可靠来源、人的具体影响和独立判断,不搬运影视或他人视频素材。",
    },
    "animal": {
        "label": "动物/自然奇闻",
        "cover_label": "动物奇闻 · 自然解说",
        "audience": "主攻动物行为、救助、罕见自然现象和轻科普奇闻",
        "guidance": "重点呈现动物做了什么反常动作、人如何介入、最后结果如何\uff1b可以轻拟人制造亲近感\uff0c但不能编造情绪和物种事实。",
    },
}

DEFAULT_CONTENT_DIRECTION = "court"


def normalize_content_direction(value: str | None) -> str:
    key = (value or "").strip().lower()
    if key in CONTENT_DIRECTIONS:
        return key
    return DEFAULT_CONTENT_DIRECTION


def content_direction_label(value: str | None) -> str:
    return CONTENT_DIRECTIONS[normalize_content_direction(value)]["label"]


def content_direction_cover_label(value: str | None) -> str:
    return CONTENT_DIRECTIONS[normalize_content_direction(value)]["cover_label"]
