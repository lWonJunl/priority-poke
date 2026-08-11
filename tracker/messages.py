import secrets


PEER_REMINDER_MESSAGE_TEMPLATES = (
    "{sender} : 아직도 {assignment}{particle} 안했다니 충격적이다. 빨리 해라ㅋ",
    "{sender} : {assignment}{particle} 아직도 안 했다고? 슬슬 시작해라ㅋㅋ",
    "{sender} : 긴급 속보! {assignment}{particle} 아직 안 했다. 지금 당장 해라ㅋ",
    "{sender} : 설마 {assignment}{particle} 잊은 건 아니지? 얼른 해라ㅋㅋ",
    "{sender} : {assignment}{particle} 미루는 현장을 발견했다. 빨리 시작해라ㅋ",
    "{sender} : 마감은 기다려주지 않는다. {assignment}{particle} 지금 해라!",
)


def korean_object_particle(value):
    """과제명의 마지막 글자에 맞는 목적격 조사를 반환한다."""
    text = str(value).rstrip()
    if not text:
        return "를"

    last_character = text[-1]
    if "가" <= last_character <= "힣":
        has_final_consonant = (ord(last_character) - ord("가")) % 28 != 0
        return "을" if has_final_consonant else "를"

    return "을(를)"


def peer_reminder_message(sender_username, assignment_title):
    template = secrets.choice(PEER_REMINDER_MESSAGE_TEMPLATES)
    return template.format(
        sender=sender_username,
        assignment=assignment_title,
        particle=korean_object_particle(assignment_title),
    )


def assignment_broadcast_message(title, usernames):
    names = ", ".join(usernames)
    return (
        f"{names}이 아직도 {title}{korean_object_particle(title)} "
        "하지 않았답니다!!"
    )


def assignment_broadcast_observer_message(title, usernames):
    names = ", ".join(usernames)
    return (
        f"{names}이 아직도 {title}{korean_object_particle(title)} "
        "아직 안했다는 소식입니다!!!"
    )


def assignment_broadcast_incomplete_message(title):
    return (
        f"{title}{korean_object_particle(title)} 아직 안했다는 사실이 "
        "다른 사람들에게 알려졌습니다. 빨리 하세요."
    )


def assignment_overdue_notice_message(title, usernames):
    names = ", ".join(usernames)
    return f"{names}이 {title} 마감 기한을 넘겼답니다 !!!"


def assignment_overdue_push_message(title, usernames):
    names = ", ".join(usernames)
    return f"{names}이 {title}의 마감 기한을 넘겼다는 소식입니다!!!"
