"""제품정보와 두 발주 작업에서만 사용하는 명시적 제품 목록."""
import re


_CODE = r"(?=[A-Za-z0-9]{0,4}[0-9])[A-Za-z0-9]{5}(?!\w)"
_LIST = re.compile(r"(?<!\w)(?P<label>제품\s*(?:코드|정보(?:\s*조회)?)?)\s*[:=]?\s*"
                   rf"(?P<codes>{_CODE}(?:(?:\s*,\s*|\s+){_CODE})+)")


def extract_list(text):
    match = _LIST.search(text)
    if not match:
        return text, ()
    codes = tuple(dict.fromkeys(re.split(r"[\s,]+", match['codes'].upper())))
    label = "제품정보 제품코드" if "정보" in match['label'] else "제품코드"
    return text[:match.start()] + label + " " + codes[0] + text[match.end():], codes


def consume_list(text, parsed_codes):
    """Remove only the exact code list already accepted by the parent parser."""
    match = _LIST.search(text)
    if match and extract_list(text)[1] == tuple(parsed_codes):
        return text[:match.start()] + " " + text[match.end():]
    return text


def requested_codes(params):
    if "exact_product_codes" not in params:
        return ()
    codes = params["exact_product_codes"]
    if (not isinstance(codes, (list, tuple)) or not codes or
            any(not isinstance(code, str) or not re.fullmatch(_CODE, code) for code in codes)):
        raise ValueError("제품코드 목록을 확인하세요. 전체 조회하지 않았습니다.")
    return tuple(dict.fromkeys(code.upper() for code in codes))


def master_filter(params, clauses, binds):
    codes = requested_codes(params)
    if codes:
        # One bounded parameter even for a large list; ASCII codes are validated above.
        clauses.append("P.Rd04_Physic_Cd IN (SELECT n.value('.', 'varchar(5)') FROM "
                       "(SELECT CONVERT(xml, ?) AS x) s CROSS APPLY s.x.nodes('/p') q(n))")
        binds.append("".join("<p>"+code+"</p>" for code in codes))


def selection_note(requested, found):
    found = {str(code).strip().upper() for code in found}
    missing = [code for code in requested if code not in found]
    return (f"요청 {len(requested)}개 중 허용된 조회조건에서 {len(requested)-len(missing)}개 확인"
            + (" / 확인되지 않은 코드: " + ", ".join(missing) if missing else ""))
