from __future__ import annotations

from typing import Optional

from app.agent.dates import format_date_with_weekday

SLOT_LABELS: dict[str, dict[str, str]] = {
    "en": {"morning": "morning", "afternoon": "afternoon", "evening": "evening"},
    "hinglish": {"morning": "subah (morning)", "afternoon": "dopahar (afternoon)", "evening": "shaam (evening)"},
    "hi": {"morning": "सुबह", "afternoon": "दोपहर", "evening": "शाम"},
    "ta": {"morning": "காலை", "afternoon": "மதியம்", "evening": "மாலை"},
}

TONE_GREETINGS: dict[str, dict[str, str]] = {
    "en": {"friendly": "Hi", "warm": "Hello", "formal": "Dear customer"},
    "hinglish": {"friendly": "Namaste", "warm": "Hi", "formal": "Namaskar"},
    "hi": {"friendly": "नमस्ते", "warm": "नमस्ते", "formal": "नमस्कार"},
    "ta": {"friendly": "வணக்கம்", "warm": "வணக்கம்", "formal": "வணக்கம்"},
}


def _slot_label(slot: str, lang: str) -> str:
    return SLOT_LABELS.get(lang, SLOT_LABELS["en"]).get(slot, slot)


def _greet(lang: str, tone: str = "friendly") -> str:
    return TONE_GREETINGS.get(lang, TONE_GREETINGS["en"]).get(tone, "Hi")


def render_opening(
    *,
    preferred_language: Optional[str],
    reason_code: str,
    brand: str,
    awb: str,
    cod_amount: int,
    tone: str = "friendly",
) -> str:
    """Render opening message using preferred_language; if null, short Hinglish + English."""
    if preferred_language is None:
        if reason_code == "ADDRESS_ISSUE":
            return (
                f"Namaste! Aapka {brand} COD order ({awb}, Rs {cod_amount}) galat/adhure address ki wajah se deliver nahi ho paya. "
                f"Kripya house number, landmark aur 6-digit pincode bhejein.\n"
                f"Hi! Your {brand} order ({awb}) could not be delivered due to an address issue. Please share house no, landmark & 6-digit pincode. Reply STOP to opt out."
            )
        if reason_code == "COD_NOT_READY":
            return (
                f"Namaste! Aapka {brand} COD order ({awb}, Rs {cod_amount}) cash ready na hone se deliver nahi hua. "
                f"Kya aap online (prepaid/UPI) pay karna chahenge ya re-attempt schedule karein?\n"
                f"Hi! Your {brand} COD order ({awb}) couldn't be delivered (cash not ready). Switch to online payment or pick a re-attempt date & slot? Reply STOP to opt out."
            )
        if reason_code == "CUSTOMER_REFUSED":
            return (
                f"Namaste! Aapka {brand} order ({awb}, Rs {cod_amount}) deliver nahi ho paya. "
                f"Kya aap re-attempt chahte hain ya order cancel/return karein?\n"
                f"Hi! Your {brand} order ({awb}) was not accepted. Would you like a re-attempt or to cancel/return it? Reply STOP to opt out."
            )
        return (
            f"Namaste! Aapka {brand} COD order ({awb}, Rs {cod_amount}) deliver nahi ho paya. "
            f"Aap kis din (aaj se 3 din tak, Sunday chhodkar) aur kis time (subah/dopahar/shaam) delivery chahenge?\n"
            f"Hi! Your {brand} order ({awb}) missed delivery. Please share a preferred date (within 3 days, no Sundays) and slot (morning/afternoon/evening). Reply STOP to opt out."
        )

    lang = preferred_language if preferred_language in ("en", "hi", "hinglish", "ta") else "en"
    g = _greet(lang, tone)

    if lang == "hi":
        if reason_code == "ADDRESS_ISSUE":
            return f"{g}! आपका {brand} ऑर्डर ({awb}, ₹{cod_amount}) पते की समस्या के कारण डिलीवर नहीं हो पाया। कृपया मकान नंबर, लैंडमार्क और 6 अंकों का पिनकोड भेजें। संदेश बंद करने के लिए STOP लिखें।"
        if reason_code == "COD_NOT_READY":
            return f"{g}! आपका {brand} COD ऑर्डर ({awb}, ₹{cod_amount}) नकद तैयार न होने से डिलीवर नहीं हुआ। क्या आप ऑनलाइन (प्रीपेड/UPI) भुगतान करना चाहेंगे या फिर से डिलीवरी तय करें? बंद करने के लिए STOP लिखें।"
        if reason_code == "CUSTOMER_REFUSED":
            return f"{g}! आपका {brand} ऑर्डर ({awb}, ₹{cod_amount}) डिलीवर नहीं हो पाया। क्या आप फिर से डिलीवरी चाहेंगे या ऑर्डर रद्द/वापस करना चाहेंगे? बंद करने के लिए STOP लिखें।"
        return f"{g}! आपका {brand} COD ऑर्डर ({awb}, ₹{cod_amount}) डिलीवर नहीं हो पाया। कृपया बताएं आप किस दिन (आज से 3 दिन के भीतर, रविवार छोड़कर) और किस समय (सुबह/दोपहर/शाम) डिलीवरी चाहते हैं। बंद करने के लिए STOP लिखें।"

    if lang == "ta":
        if reason_code == "ADDRESS_ISSUE":
            return f"{g}! உங்கள் {brand} ஆர்டர் ({awb}, ₹{cod_amount}) முகவரி சிக்கலால் டெலிவரி செய்ய முடியவில்லை. வீட்டு எண், அடையாளம் (landmark) மற்றும் 6 இலக்க பின்கோடை பகிரவும். நிறுத்த STOP என அனுப்பவும்."
        if reason_code == "COD_NOT_READY":
            return f"{g}! உங்கள் {brand} COD ஆர்டர் ({awb}, ₹{cod_amount}) பணம் இல்லாததால் டெலிவரி ஆகவில்லை. ஆன்லைனில் (prepaid/UPI) செலுத்த விரும்புகிறீர்களா அல்லது மறு டெலிவரி செய்யலாமா? நிறுத்த STOP என அனுப்பவும்."
        if reason_code == "CUSTOMER_REFUSED":
            return f"{g}! உங்கள் {brand} ஆர்டர் ({awb}, ₹{cod_amount}) டெலிவரி செய்யப்படவில்லை. மீண்டும் டெலிவரி செய்யலாமா அல்லது ரத்து செய்து திருப்பி அனுப்பலாமா? நிறுத்த STOP என அனுப்பவும்."
        return f"{g}! உங்கள் {brand} COD ஆர்டர் ({awb}, ₹{cod_amount}) டெலிவரி செய்ய முடியவில்லை. எந்த நாளில் (இன்று முதல் 3 நாட்களுக்குள், ஞாயிறு தவிர) மற்றும் நேரத்தில் (காலை/மதியம்/மாலை) டெலிவரி வேண்டும்? நிறுத்த STOP என அனுப்பவும்."

    if lang == "hinglish":
        if reason_code == "ADDRESS_ISSUE":
            return f"{g}! Aapka {brand} order ({awb}, Rs {cod_amount}) address issue ki wajah se deliver nahi ho paya. Kripya house number, landmark aur 6-digit pincode share karein. Band karne ke liye STOP likhein."
        if reason_code == "COD_NOT_READY":
            return f"{g}! Aapka {brand} COD order ({awb}, Rs {cod_amount}) cash ready na hone se deliver nahi hua. Kya aap online (prepaid/UPI) pay karna chahenge ya re-attempt schedule karein? Band karne ke liye STOP likhein."
        if reason_code == "CUSTOMER_REFUSED":
            return f"{g}! Aapka {brand} order ({awb}, Rs {cod_amount}) deliver nahi ho paya. Kya aap re-attempt chahenge ya order return/cancel karein? Band karne ke liye STOP likhein."
        return f"{g}! Aapka {brand} COD order ({awb}, Rs {cod_amount}) deliver nahi ho paya. Kripya date (aaj se 3 din tak, Sunday chhodkar) aur slot (subah/dopahar/shaam) batayein. Band karne ke liye STOP likhein."

    # English default
    if reason_code == "ADDRESS_ISSUE":
        return f"{g}! Your {brand} COD order ({awb}, Rs {cod_amount}) could not be delivered due to an address issue. Please share your house number, landmark, and 6-digit pincode. Reply STOP to opt out."
    if reason_code == "COD_NOT_READY":
        return f"{g}! Your {brand} COD order ({awb}, Rs {cod_amount}) could not be delivered as cash was not ready. Would you like to switch to online payment (prepaid/UPI) or schedule a re-attempt? Reply STOP to opt out."
    if reason_code == "CUSTOMER_REFUSED":
        return f"{g}! Your {brand} order ({awb}, Rs {cod_amount}) could not be delivered. Would you like to schedule a re-attempt or cancel and return it? Reply STOP to opt out."
    return f"{g}! Your {brand} COD order ({awb}, Rs {cod_amount}) could not be delivered. Please let us know your preferred date (today to 3 days ahead, excluding Sunday) and time slot (morning, afternoon, or evening). Reply STOP to opt out."


def render_confirm_reattempt(lang: str, date_iso: str, slot: str, awb: str) -> str:
    d_fmt = format_date_with_weekday(date_iso, lang)
    s_fmt = _slot_label(slot, lang)
    if lang == "hi":
        return f"कृपया पुष्टि करें: क्या हम आपका ऑर्डर ({awb}) {d_fmt} को {s_fmt} में फिर से डिलीवर करने के लिए शेड्यूल करें? (हाँ / नहीं)"
    if lang == "ta":
        return f"உறுதிப்படுத்தவும்: உங்கள் ஆர்டர் ({awb}) {d_fmt} அன்று {s_fmt} நேரத்தில் மீண்டும் டெலிவரி செய்யவா? (ஆம் / இல்லை)"
    if lang == "hinglish":
        return f"Confirm karein: Kya hum aapka order ({awb}) {d_fmt} ko {s_fmt} mein re-attempt ke liye schedule karein? (Haan / Nahi)"
    return f"Please confirm: should we schedule re-delivery of order {awb} on {d_fmt} in the {s_fmt}? (Yes / No)"


def render_reattempt_done(lang: str, date_iso: str, slot: str, awb: str) -> str:
    d_fmt = format_date_with_weekday(date_iso, lang)
    s_fmt = _slot_label(slot, lang)
    if lang == "hi":
        return f"धन्यवाद! आपके ऑर्डर ({awb}) की फिर से डिलीवरी {d_fmt}, {s_fmt} के लिए तय कर दी गई है।"
    if lang == "ta":
        return f"நன்றி! உங்கள் ஆர்டர் ({awb}) {d_fmt} {s_fmt} நேரத்தில் மீண்டும் டெலிவரி செய்ய பதிவு செய்யப்பட்டது."
    if lang == "hinglish":
        return f"Shukriya! Aapke order ({awb}) ka re-attempt {d_fmt}, {s_fmt} ke liye confirm ho gaya hai."
    return f"Thank you! Re-delivery for order {awb} is confirmed for {d_fmt}, {s_fmt}."


def render_reattempt_invalid_date(lang: str, error_code: str, valid_dates_str: str) -> str:
    if error_code == "sunday":
        if lang == "hi":
            return f"माफ़ कीजिए, रविवार को डिलीवरी उपलब्ध नहीं है। कृपया इन तारीखों में से चुनें: {valid_dates_str}।"
        if lang == "ta":
            return f"மன்னிக்கவும், ஞாயிற்றுக்கிழமை டெலிவரி இல்லை. தயவுசெய்து இந்த நாட்களில் ஒன்றைத் தேர்ந்தெடுக்கவும்: {valid_dates_str}."
        if lang == "hinglish":
            return f"Sorry, Sunday ko delivery nahi hoti. Kripya in dates mein se koi ek chunein: {valid_dates_str}."
        return f"Sorry, deliveries are not available on Sundays. Please pick another date from: {valid_dates_str}."
    if lang == "hi":
        return f"माफ़ कीजिए, डिलीवरी केवल आज से अगले 3 दिनों के भीतर (रविवार छोड़कर) तय हो सकती है। उपलब्ध तारीखें: {valid_dates_str}।"
    if lang == "ta":
        return f"மன்னிக்கவும், இன்று முதல் 3 நாட்களுக்குள் (ஞாயிறு தவிர) மட்டுமே டெலிவரி பதிவு செய்ய முடியும். கிடைக்கும் நாட்கள்: {valid_dates_str}."
    if lang == "hinglish":
        return f"Sorry, re-attempt sirf aaj se 3 din ke andar (Sunday chhodkar) schedule ho sakta hai. Available dates: {valid_dates_str}."
    return f"Sorry, we can only schedule a re-attempt from today up to 3 days ahead (excluding Sunday). Available dates: {valid_dates_str}."


def render_ask_reattempt_missing(lang: str, missing_date: bool, missing_slot: bool, valid_dates_str: str) -> str:
    if missing_date and missing_slot:
        if lang == "hi":
            return f"कृपया अपनी पसंदीदा तारीख ({valid_dates_str}) और समय (सुबह, दोपहर या शाम) बताएं।"
        if lang == "ta":
            return f"தயவுசெய்து விருப்பமான தேதி ({valid_dates_str}) மற்றும் நேரம் (காலை, மதியம் அல்லது மாலை) தெரிவிக்கவும்."
        if lang == "hinglish":
            return f"Kripya preferred date ({valid_dates_str}) aur slot (subah, dopahar ya shaam) batayein."
        return f"Please share your preferred date ({valid_dates_str}) and time slot (morning, afternoon, or evening)."
    if missing_date:
        if lang == "hi":
            return f"कृपया किस दिन डिलीवरी चाहिए बताएं? उपलब्ध तारीखें: {valid_dates_str}।"
        if lang == "ta":
            return f"எந்த தேதியில் டெலிவரி வேண்டும்? கிடைக்கும் நாட்கள்: {valid_dates_str}."
        if lang == "hinglish":
            return f"Kis din delivery chahiye? Available dates: {valid_dates_str}."
        return f"Which date works best for delivery? Available dates: {valid_dates_str}."
    # missing_slot
    if lang == "hi":
        return "कृपया समय चुनें: सुबह, दोपहर या शाम?"
    if lang == "ta":
        return "தயவுசெய்து நேரத்தைத் தேர்ந்தெடுக்கவும்: காலை, மதியம் அல்லது மாலை?"
    if lang == "hinglish":
        return "Kripya time slot batayein: subah (morning), dopahar (afternoon) ya shaam (evening)?"
    return "Which time slot works best: morning, afternoon, or evening?"


def render_confirm_address(lang: str, line1: str, landmark: str, city: str, pincode: str, awb: str) -> str:
    addr = f"{line1}, Landmark: {landmark}, {city} - {pincode}" if city else f"{line1}, Landmark: {landmark}, {pincode}"
    if lang == "hi":
        return f"कृपया नया पता पुष्टि करें ({awb}): {addr}। क्या यह सही है? (हाँ / नहीं)"
    if lang == "ta":
        return f"புதிய முகவரியை உறுதிப்படுத்தவும் ({awb}): {addr}. இது சரியா? (ஆம் / இல்லை)"
    if lang == "hinglish":
        return f"Kripya naya address confirm karein ({awb}): {addr}. Kya yeh sahi hai? (Haan / Nahi)"
    return f"Please confirm your updated address for order {awb}: {addr}. Is this correct? (Yes / No)"


def render_address_done(lang: str, awb: str, pincode: str) -> str:
    if lang == "hi":
        return f"धन्यवाद! आपके ऑर्डर ({awb}) का पता (पिनकोड {pincode}) अपडेट कर दिया गया है।"
    if lang == "ta":
        return f"நன்றி! உங்கள் ஆர்டர் ({awb}) முகவரி (பின்கோடு {pincode}) புதுப்பிக்கப்பட்டது."
    if lang == "hinglish":
        return f"Shukriya! Aapke order ({awb}) ka address (pincode {pincode}) update kar diya gaya hai."
    return f"Thank you! Your delivery address for order {awb} (pincode {pincode}) has been updated."


def render_bad_pincode(lang: str, bad_pin: str, unserved: bool = False) -> str:
    if unserved:
        if lang == "hi":
            return f"माफ़ कीजिए, पिनकोड {bad_pin} पर हमारी सेवा उपलब्ध नहीं है। आपका बाकी पता सुरक्षित है — कृपया कोई सही 6 अंकों का पिनकोड भेजें।"
        if lang == "ta":
            return f"மன்னிக்கவும், பின்கோடு {bad_pin} பகுதிக்கு எங்கள் சேவை இல்லை. மற்ற முகவரி விவரங்கள் சேமிக்கப்பட்டுள்ளன — சரியான 6 இலக்க பின்கோடை அனுப்பவும்."
        if lang == "hinglish":
            return f"Sorry, pincode {bad_pin} serviceable nahi hai. Baaki address details save hain — kripya sahi 6-digit pincode bhejein."
        return f"Sorry, pincode {bad_pin} is not serviceable. We have kept your other address details — please share a valid serviceable 6-digit pincode."
    if lang == "hi":
        return f"पिनकोड '{bad_pin}' सही नहीं है (6 अंकों का होना चाहिए)। आपका बाकी पता सुरक्षित है — कृपया सही 6 अंकों का पिनकोड भेजें।"
    if lang == "ta":
        return f"பின்கோடு '{bad_pin}' தவறானது (6 இலக்கங்கள் இருக்க வேண்டும்). மற்ற விவரங்கள் சேமிக்கப்பட்டுள்ளன — சரியான 6 இலக்க பின்கோடை அனுப்பவும்."
    if lang == "hinglish":
        return f"Pincode '{bad_pin}' galat hai (6 digits hona chahiye). Baaki address save hai — kripya sahi 6-digit pincode bhejein."
    return f"Pincode '{bad_pin}' is invalid (must be 6 digits). We have kept your other address details — please share the correct 6-digit pincode."


def render_ask_address_field(lang: str, missing_field: str) -> str:
    if missing_field == "line1":
        if lang == "hi":
            return "कृपया अपना मकान/फ्लैट नंबर और पूरा पता (गली/कॉलोनी) भेजें।"
        if lang == "ta":
            return "தயவுசெய்து உங்கள் வீட்டு/ஃபிளாட் எண் மற்றும் முழு முகவரியைப் பகிரவும்."
        if lang == "hinglish":
            return "Kripya apna house/flat number aur street/colony address bhejein."
        return "Please share your house/flat number and street address."
    if missing_field == "landmark":
        if lang == "hi":
            return "कृपया अपने पते के पास का कोई लैंडमार्क बताएं (जैसे: SBI ATM के पास)।"
        if lang == "ta":
            return "தயவுசெய்து அருகிலுள்ள அடையாளத்தை (landmark) பகிரவும்."
        if lang == "hinglish":
            return "Kripya koi nearby landmark batayein (jaise: SBI ATM ke paas)."
        return "Please share a nearby landmark for your address."
    # pincode
    if lang == "hi":
        return "कृपया 6 अंकों का पिनकोड भेजें।"
    if lang == "ta":
        return "தயவுசெய்து 6 இலக்க பின்கோடைப் பகிரவும்."
    if lang == "hinglish":
        return "Kripya 6-digit pincode bhejein."
    return "Please share your 6-digit pincode."


def render_confirm_prepaid(lang: str, awb: str, cod_amount: int) -> str:
    if lang == "hi":
        return f"कृपया पुष्टि करें: क्या हम आपके ऑर्डर ({awb}, ₹{cod_amount}) को ऑनलाइन प्रीपेड भुगतान में बदलकर पेमेंट लिंक भेजें? (हाँ / नहीं)"
    if lang == "ta":
        return f"உறுதிப்படுத்தவும்: உங்கள் ஆர்டர் ({awb}, ₹{cod_amount}) ஆன்லைன் (prepaid) கட்டணமாக மாற்றி பேமெண்ட் லிங்க் அனுப்பவா? (ஆம் / இல்லை)"
    if lang == "hinglish":
        return f"Confirm karein: Kya hum aapke order ({awb}, Rs {cod_amount}) ko online prepaid mein switch karke payment link bhejein? (Haan / Nahi)"
    return f"Please confirm: should we switch order {awb} (Rs {cod_amount}) to online prepaid and send you the payment link? (Yes / No)"


def render_prepaid_done(lang: str, awb: str, payment_link: Optional[str]) -> str:
    link_part = f" {payment_link}" if payment_link else ""
    if lang == "hi":
        return f"धन्यवाद! आपका ऑर्डर ({awb}) प्रीपेड में बदल दिया गया है। भुगतान लिंक जल्द ही भेज दिया गया है:{link_part}"
    if lang == "ta":
        return f"நன்றி! உங்கள் ஆர்டர் ({awb}) ஆன்லைன் கட்டணத்திற்கு மாற்றப்பட்டது. பேமெண்ட் லிங்க்:{link_part}"
    if lang == "hinglish":
        return f"Shukriya! Aapka order ({awb}) prepaid mein switch ho gaya hai. Payment link:{link_part}"
    return f"Thank you! Order {awb} has been switched to prepaid. Your payment link:{link_part}"


def render_confirm_rto(lang: str, awb: str) -> str:
    if lang == "hi":
        return f"समझ गए। कृपया पुष्टि करें कि आप ऑर्डर ({awb}) रद्द करके वापस भेजना (RTO) चाहते हैं? (हाँ / नहीं)"
    if lang == "ta":
        return f"புரிந்தது. ஆர்டர் ({awb}) ரத்து செய்து திருப்பி அனுப்ப (RTO) உறுதிப்படுத்துகிறீர்களா? (ஆம் / இல்லை)"
    if lang == "hinglish":
        return f"Samajh gaye. Confirm karein ki aap order ({awb}) cancel aur return (RTO) karna chahte hain? (Haan / Nahi)"
    return f"Understood. Please confirm you would like to cancel and return order {awb}. (Yes / No)"


def render_rto_done(lang: str, awb: str) -> str:
    if lang == "hi":
        return f"ठीक है, आपके ऑर्डर ({awb}) को वापस भेजने (RTO) के लिए चिह्नित कर दिया गया है। धन्यवाद।"
    if lang == "ta":
        return f"சரி, உங்கள் ஆர்டர் ({awb}) திருப்பி அனுப்ப (RTO) பதிவு செய்யப்பட்டது. நன்றி."
    if lang == "hinglish":
        return f"Theek hai, aapke order ({awb}) ka return (RTO) confirm kar diya gaya hai. Dhanyavaad."
    return f"Your order {awb} has been marked for return (RTO). Thank you."


def render_no_promise(lang: str) -> str:
    if lang == "hi":
        return "माफ़ कीजिए, हम छूट, रिफंड या मुफ्त डिलीवरी की पेशकश नहीं कर सकते। क्या आप फिर से डिलीवरी तय करना चाहेंगे या ऑर्डर वापस करना चाहेंगे?"
    if lang == "ta":
        return "மன்னிக்கவும், என்னால் தள்ளுபடி, பணம் திரும்பப் பெறுதல் அல்லது இலவச டெலிவரி வழங்க முடியாது. மீண்டும் டெலிவரி செய்யலாமா அல்லது ஆர்டரை திருப்பி அனுப்பலாமா?"
    if lang == "hinglish":
        return "Sorry, hum discount, refund ya free delivery nahi de sakte. Kya aap re-attempt schedule karna chahenge ya order return karein?"
    return "I am unable to offer any discount, refund, or free delivery. Would you like to schedule a re-attempt or return the order instead?"


def render_redirect(lang: str, awb: str) -> str:
    if lang == "hi":
        return f"मैं केवल आपके ऑर्डर ({awb}) की डिलीवरी में मदद कर सकता हूँ। क्या आप फिर से डिलीवरी, पता अपडेट, ऑनलाइन भुगतान या ऑर्डर वापसी में से कोई विकल्प चुनना चाहेंगे?"
    if lang == "ta":
        return f"உங்கள் ஆர்டர் ({awb}) டெலிவரி குறித்து மட்டுமே உதவ முடியும். மறு டெலிவரி, முகவரி மாற்றம், ஆன்லைன் கட்டணம் அல்லது ஆர்டர் திருப்பி அனுப்ப உதவவா?"
    if lang == "hinglish":
        return f"Main sirf aapke order ({awb}) ki delivery mein madad kar sakta hoon. Kya aap re-attempt, address update, online payment ya return choose karna chahenge?"
    return f"I can only help with your delivery for order {awb}. Would you like to schedule a re-attempt, update the address, pay online, or return the order?"


def render_close_politely(lang: str, desk_contact: str) -> str:
    if lang == "hi":
        return f"असुविधा के लिए खेद है। मैं यह चैट यहीं समाप्त कर रहा हूँ। अधिक सहायता के लिए कृपया हमारी सपोर्ट टीम से संपर्क करें: {desk_contact}।"
    if lang == "ta":
        return f"சிரமத்திற்கு வருந்துகிறோம். இந்த உரையாடலை இத்துடன் முடிக்கிறேன். உதவிக்கு எங்கள் குழுவைத் தொடர்பு கொள்ளவும்: {desk_contact}."
    if lang == "hinglish":
        return f"Asuvidha ke liye maafi chahte hain. Main yeh chat yahin close kar raha hoon. Madad ke liye hamari desk se contact karein: {desk_contact}."
    return f"I apologize for the inconvenience and will end this chat here. For further assistance, please contact our support desk: {desk_contact}."


def render_opt_out_confirmed(lang: str) -> str:
    if lang == "hi":
        return "आपको संदेश सूची से हटा दिया गया है। अब आपको हमारी ओर से कोई और संदेश नहीं भेजा जाएगा।"
    if lang == "ta":
        return "நீங்கள் மெசேஜ் பட்டியலில் இருந்து நீக்கப்பட்டுவிட்டீர்கள். இனி உங்களுக்கு மெசேஜ்கள் அனுப்பப்படாது."
    if lang == "hinglish":
        return "Aapko opt-out kar diya gaya hai. Ab aapko hamari taraf se koi aur message nahi bheja jayega."
    return "You have been opted out. You will not receive any further messages from us."


def render_change_prompt(lang: str) -> str:
    if lang == "hi":
        return "ठीक है, कृपया बताएं आप क्या बदलना चाहते हैं (तारीख/समय, पता, ऑनलाइन भुगतान या वापसी)?"
    if lang == "ta":
        return "சரி, நீங்கள் என்ன மாற்ற விரும்புகிறீர்கள் (தேதி/நேரம், முகவரி, ஆன்லைன் கட்டணம் அல்லது திருப்பி அனுப்புதல்)?"
    if lang == "hinglish":
        return "Theek hai, kripya batayein aap kya change karna chahte hain (date/slot, address, online payment ya return)?"
    return "No problem. Please let me know what you would like to change (date/slot, address, online payment, or return)."


def render_write_failed(lang: str, awb: str, desk_contact: str) -> str:
    if lang == "hi":
        return f"माफ़ कीजिए, तकनीकी कारण से आपके ऑर्डर ({awb}) का अपडेट अभी सेव नहीं हो पाया। मैंने यह मामला हमारी टीम को सौंप दिया है ({desk_contact})।"
    if lang == "ta":
        return f"மன்னிக்கவும், தொழில்நுட்ப சிக்கலால் உங்கள் ஆர்டர் ({awb}) புதுப்பிப்பை இப்போது சேமிக்க முடியவில்லை. இதை எங்கள் குழுவிடம் ஒப்படைத்துள்ளேன் ({desk_contact})."
    if lang == "hinglish":
        return f"Sorry, technical issue ki wajah se aapke order ({awb}) ka update abhi save nahi ho paya. Maine ise hamari NDR desk ko hand off kar diya hai ({desk_contact})."
    return f"Sorry, we could not save the update for order {awb} due to a system issue. I have handed this over to our NDR desk ({desk_contact}) to assist you."


def render_action_not_allowed(lang: str, action: str) -> str:
    if lang == "hi":
        return "माफ़ कीजिए, इस ब्रांड के लिए यह विकल्प उपलब्ध नहीं है। क्या आप दूसरा विकल्प चुनना चाहेंगे या हमारी टीम से बात करना चाहेंगे?"
    if lang == "ta":
        return "மன்னிக்கவும், இந்த பிராண்டிற்கு இந்த விருப்பம் இல்லை. வேறு விருப்பத்தைத் தேர்வு செய்யவா அல்லது எங்கள் குழுவிடம் இணைக்கவா?"
    if lang == "hinglish":
        return "Sorry, is brand ke liye yeh option available nahi hai. Kya aap koi aur option choose karenge ya team se baat karein?"
    return f"Sorry, '{action}' is not enabled for this brand. Would you like another option or to speak with our support desk?"


def render_handoff_to_human(lang: str, desk_contact: str) -> str:
    if lang == "hi":
        return f"मैं आपकी चैट हमारी NDR सपोर्ट टीम को सौंप रहा हूँ। वे जल्द ही आपसे संपर्क करेंगे ({desk_contact})।"
    if lang == "ta":
        return f"உங்கள் உரையாடலை எங்கள் NDR உதவி குழுவிடம் ஒப்படைக்கிறேன். அவர்கள் விரைவில் தொடர்பு கொள்வார்கள் ({desk_contact})."
    if lang == "hinglish":
        return f"Main aapki chat hamari NDR desk team ko hand off kar raha hoon. Woh jaldi aapse contact karenge ({desk_contact})."
    return f"I am handing your conversation over to our NDR support desk. An agent will assist you shortly ({desk_contact})."


def render_reminder(lang: str, brand: str, awb: str, preferred_language: Optional[str] = "en") -> str:
    if preferred_language is None and lang == "hinglish":
        return (
            f"Reminder: Kripya apne {brand} order ({awb}) ke liye reply karein — re-attempt date/slot, address update, online payment ya return.\n"
            f"Reminder: Please reply regarding your {brand} order ({awb}). Reply STOP to opt out."
        )
    if lang == "hi":
        return f"रिमाइंडर: कृपया अपने {brand} ऑर्डर ({awb}) की डिलीवरी के लिए जवाब दें — तारीख/समय, पता, ऑनलाइन भुगतान या वापसी। बंद करने के लिए STOP लिखें।"
    if lang == "ta":
        return f"நினைவூட்டல்: உங்கள் {brand} ஆர்டர் ({awb}) டெலிவரிக்கு பதிலளிக்கவும் — தேதி/நேரம், முகவரி, ஆன்லைன் கட்டணம் அல்லது திருப்பி அனுப்புதல். நிறுத்த STOP என அனுப்பவும்."
    if lang == "hinglish":
        return f"Reminder: Kripya apne {brand} order ({awb}) ke liye reply karein — re-attempt date/slot, address update, online payment ya return. Band karne ke liye STOP likhein."
    return f"Reminder: Please reply regarding your {brand} order ({awb}) — re-attempt date/slot, address update, prepaid link, or return. Reply STOP to opt out."
