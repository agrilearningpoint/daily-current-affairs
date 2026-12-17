# -*- coding: utf-8 -*-
"""
EDUCATIONAL CONTENT INTELLIGENCE ENGINE
=======================================
Transforms verified news items into magazine-grade bilingual competitive-exam
study material (News + Explanation + Subject Knowledge + Examination Understanding)
strictly grounded in verified source evidence and authoritative institutional/concept
reference data.

Design principles:
- Zero fabricated statistics, dates, or story-specific claims.
- Adaptive article structure based on topic category (Agriculture, Schemes,
  Economy/Banking, Science/Tech, Environment, Polity, International, Defence, State).
- Claim-to-source traceability and explicit separation of event_date vs published_at.
- Bilingual parity (formal exam-grade English and natural competitive-exam Hindi).
- Non-destructive enrichment: preserves accepted PDF layout contracts (`key_points_en/hi`,
  `detailed_explanation_en/hi`, `exam_fact_en/hi`, `static_facts`) while adding structured
  `educational_sections` and `claim_traceability`.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from pipeline.content_sanitizer import (
    clean_explanation_text,
    clean_line,
    strip_scraping_artifacts,
)
from pipeline.hindi_postfix import apply_glossary

logger = logging.getLogger("pipeline.educational_writer")

DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")

# --------------------------------------------------------------------------- #
# 1. Topic-Category Detection
# --------------------------------------------------------------------------- #
_CATEGORY_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("agriculture", re.compile(
        r"\b(?:msp|minimum\s+support\s+price|rabi|kharif|zaid|crop|crops|farmer|farmers|"
        r"agriculture|agricultural|icar|iari|nabard|fci|apeda|nafed|cacp|kisan|horticulture|"
        r"irrigation|soil|fertilizer|fertiliser|seed|seeds|safflower|lentil|wheat|paddy|mustard|"
        r"cotton|sugarcane|pulses|oilseeds|dairy|livestock|fisheries|aquaculture|agronomy|fpo)\b", re.I)),
    ("government_scheme", re.compile(
        r"\b(?:yojana|scheme|abhiyan|mission|pm-\w+|pradhan\s+mantri|subsidy|beneficiar|"
        r"outlay|cabinet\s+approv|central\s+sector|centrally\s+sponsored|portal\s+launch)\b", re.I)),
    ("economy_banking", re.compile(
        r"\b(?:rbi|repo\s+rate|monetary\s+policy|gdp|inflation|cpi|wpi|sebi|fdi|export|import|"
        r"trade\s+agreement|fta|tariff|gst|fiscal|budget|banking|credit|microfinance|msme|cci|"
        r"competition\s+commission|upi|npci|disinvestment|forex)\b", re.I)),
    ("science_tech", re.compile(
        r"\b(?:isro|drdo|csir|crri|icmr|ai|artificial\s+intelligence|satellite|space|rocket|"
        r"quantum|semiconductor|biotech|genome|vaccine|steel\s+slag|drone|digital\s+public|"
        r"cyber|5g|6g|supercomputer|research\s+institute)\b", re.I)),
    ("environment", re.compile(
        r"\b(?:climate|carbon|emission|renewable|solar|wind\s+energy|green\s+hydrogen|wetland|"
        r"ramsar|biodiversity|wildlife|tiger|forest|pollution|aqi|cop\d+|net[\s-]zero|glacial)\b", re.I)),
    ("defence", re.compile(
        r"\b(?:defence|defense|army|navy|air\s+force|missile|exercise|frigates?|submarine|"
        r"corvette|drdo|hal|bel|ordnance|coast\s+guard|border\s+security)\b", re.I)),
    ("international", re.compile(
        r"\b(?:bilateral|multilateral|summit|treaty|mou|un\b|united\s+nations|g20|brics|sco|"
        r"asean|quad|eu\b|european\s+union|world\s+bank|imf|wto|who|fao|foreign\s+minister)\b", re.I)),
    ("polity_governance", re.compile(
        r"\b(?:parliament|supreme\s+court|high\s+court|constitution|bill\b|act\b|ordinance|"
        r"election\s+commission|niti\s+aayog|governor|panchayat|lok\s+sabha|rajya\s+sabha|cag)\b", re.I)),
    ("awards_sports", re.compile(
        r"\b(?:award|prize|padma|bharat\s+ratna|nobel|championship|tournament|medal|olympic|"
        r"asian\s+games|world\s+cup|grand\s+slam|cricket|badminton|chess)\b", re.I)),
]

# Exam targets tailored per category
_CATEGORY_EXAM_FOCUS: Dict[str, Tuple[str, str]] = {
    "agriculture": (
        "High-priority for UPSSSC AGTA, IBPS AFO, NABARD Grade A, FCI, and ICAR exams: remember the crop season, implementing ministry/body, exact quantitative figures, and agronomic or institutional mechanism.",
        "UPSSSC AGTA, IBPS AFO, NABARD ग्रेड A, FCI और ICAR परीक्षाओं के लिए अत्यंत महत्वपूर्ण: फसल ऋतु, कार्यान्वयन मंत्रालय/निकाय, सटीक आंकड़े और कृषि या संस्थागत तंत्र को याद रखें।",
    ),
    "government_scheme": (
        "Important for UPSSSC AGTA, IBPS AFO, NABARD, and State PCS: focus on the nodal ministry, target beneficiaries, funding/outlay structure, and delivery mechanism of the initiative.",
        "UPSSSC AGTA, IBPS AFO, NABARD और राज्य PCS के लिए महत्वपूर्ण: नोडल मंत्रालय, लक्षित लाभार्थी, वित्तीय आवंटन और योजना के कार्यान्वयन तंत्र पर ध्यान दें।",
    ),
    "economy_banking": (
        "High-yield for IBPS AFO, NABARD, RBI, and State PCS: note the regulatory authority, policy instrument, exact percentage or financial figures, and macroeconomic or trade impact.",
        "IBPS AFO, NABARD, RBI और राज्य PCS के लिए उपयोगी: नियामक संस्था, नीतिगत उपकरण, सटीक प्रतिशत या वित्तीय आंकड़े तथा आर्थिक या व्यापारिक प्रभाव को ध्यान में रखें।",
    ),
    "science_tech": (
        "Relevant for ICAR, UPSSSC AGTA, and State PCS Science & Tech: remember the developing institution (such as CSIR, ISRO, DRDO, or ICAR), core technology principle, and practical application.",
        "ICAR, UPSSSC AGTA और राज्य PCS विज्ञान एवं प्रौद्योगिकी के लिए उपयोगी: विकसित करने वाले संस्थान (जैसे CSIR, ISRO, DRDO या ICAR), मूल तकनीकी सिद्धांत और व्यावहारिक उपयोग को याद रखें।",
    ),
    "environment": (
        "Important for NABARD, ICAR, and State PCS Environment sections: focus on ecological significance, statutory/international framework, and conservation or climate-resilience impact.",
        "NABARD, ICAR और राज्य PCS पर्यावरण खंड के लिए महत्वपूर्ण: पारिस्थितिक महत्व, वैधानिक/अंतरराष्ट्रीय ढांचे और संरक्षण या जलवायु-लचीलेपन के प्रभाव पर ध्यान दें।",
    ),
    "defence": (
        "Important for competitive exam Defence & Security current affairs: note the participating force/agency, platform or exercise name, location, and strategic capability.",
        "प्रतियोगी परीक्षाओं के रक्षा एवं सुरक्षा खंड के लिए महत्वपूर्ण: सहभागी बल/एजेंसी, प्रणाली या अभ्यास का नाम, स्थान और सामरिक क्षमता को याद रखें।",
    ),
    "international": (
        "Relevant for National/International Affairs in NABARD, FCI, and State PCS: remember the partner country/bloc, agreement scope, institutional venue, and strategic relevance for India.",
        "NABARD, FCI और राज्य PCS के अंतरराष्ट्रीय खंड के लिए उपयोगी: भागीदार देश/समूह, समझौते का दायरा, संस्थागत मंच और भारत के लिए रणनीतिक महत्व याद रखें।",
    ),
    "polity_governance": (
        "Key for Polity & Governance in State PCS, FCI, and UPSSSC exams: remember the constitutional/statutory body, institutional mandate, and administrative outcome.",
        "राज्य PCS, FCI और UPSSSC परीक्षाओं के राजव्यवस्था एवं शासन खंड के लिए महत्वपूर्ण: संवैधानिक/वैधानिक निकाय, संस्थागत अधिकार क्षेत्र और प्रशासनिक परिणाम को याद रखें।",
    ),
    "awards_sports": (
        "Useful for Static GK and Current Affairs MCQs: remember the recipient/winner, awarding body or tournament, edition/venue, and key achievement.",
        "स्थैतिक सामान्य ज्ञान और करंट अफेयर्स के लिए उपयोगी: पुरस्कार विजेता/प्राप्तकर्ता, प्रदाता संस्था या टूर्नामेंट, संस्करण/स्थल और प्रमुख उपलब्धि याद रखें।",
    ),
    "general": (
        "Important for competitive examinations (UPSSSC AGTA, IBPS AFO, NABARD, FCI, State PCS): focus on the implementing institution, verified figures, location, and policy objective.",
        "प्रतियोगी परीक्षाओं (UPSSSC AGTA, IBPS AFO, NABARD, FCI, राज्य PCS) के लिए महत्वपूर्ण: कार्यान्वयन संस्था, सत्यापित आंकड़े, स्थान और नीतिगत उद्देश्य पर ध्यान दें।",
    ),
}

# --------------------------------------------------------------------------- #
# 2. Verified Authoritative Bilingual Concept Knowledge Base
#    (Purely conceptual/institutional knowledge — never story-specific numbers)
# --------------------------------------------------------------------------- #
CONCEPT_KNOWLEDGE_BASE: List[Tuple[re.Pattern, str, str, str, str]] = [
    # (pattern, concept_key, concept_en, concept_hi, importance_en)
    (
        re.compile(r"\b(?:msp|minimum\s+support\s+price|cacp)\b", re.I),
        "MSP",
        "Minimum Support Price (MSP) is the guaranteed floor price announced by the Government of India before each sowing season to protect farmers against sharp market price drops. It is recommended by the Commission for Agricultural Costs and Prices (CACP) based on production cost (A2+FL — actual paid-out cost plus imputed value of family labour) and approved by the Cabinet Committee on Economic Affairs (CCEA).",
        "न्यूनतम समर्थन मूल्य (MSP) भारत सरकार द्वारा प्रत्येक बुवाई सत्र से पहले घोषित एक सुनिश्चित आधार मूल्य है, जो किसानों को बाजार मूल्य में भारी गिरावट से बचाता है। इसकी सिफारिश कृषि लागत एवं मूल्य आयोग (CACP) उत्पादन लागत (A2+FL — वास्तविक नकद लागत तथा पारिवारिक श्रम का आरोपित मूल्य) के आधार पर करता है और आर्थिक मामलों की मंत्रिमंडलीय समिति (CCEA) इसे मंजूरी देती है।",
        "MSP provides income certainty to farmers, guides cropping-pattern diversification toward oilseeds and pulses, and underpins public procurement for food security.",
    ),
    (
        re.compile(r"\b(?:rabi\s+crop|rabi\s+season|rabi\s+marketing|safflower|lentil|mustard|wheat|barley|gram)\b", re.I),
        "RABI_CROPS",
        "Rabi crops are winter-season crops sown between October and December and harvested between March and May. Major Rabi crops include wheat, barley, gram, lentil (masoor), rapeseed-mustard, and safflower (kusum); they rely largely on winter moisture and assured irrigation.",
        "रबी फसलें शीतकालीन फसलें हैं, जिनकी बुवाई अक्टूबर से दिसंबर के बीच और कटाई मार्च से मई के बीच होती है। प्रमुख रबी फसलों में गेहूँ, जौ, चना, मसूर, सरसों-तोरिया और कुसुम (सैफ्लावर) शामिल हैं; ये मुख्यतः शीतकालीन नमी और सिंचाई पर निर्भर करती हैं।",
        "Stable Rabi production and price support directly strengthen rural household incomes, edible-oil self-reliance, and national buffer stocks.",
    ),
    (
        re.compile(r"\b(?:kharif\s+crop|kharif\s+season|kharif\s+marketing|paddy|tur|moong|urad|soybean|groundnut)\b", re.I),
        "KHARIF_CROPS",
        "Kharif crops are monsoon-season crops sown with the onset of the Southwest Monsoon (June–July) and harvested in September–October. Major Kharif crops include paddy (rice), maize, jowar, bajra, tur (arhar), moong, urad, cotton, groundnut, and soybean.",
        "खरीफ फसलें मानसून ऋतु की फसलें हैं, जिनकी बुवाई दक्षिण-पश्चिम मानसून के आगमन (जून–जुलाई) के साथ और कटाई सितंबर–अक्टूबर में होती है। प्रमुख खरीफ फसलों में धान, मक्का, ज्वार, बाजरा, अरहर, मूंग, उड़द, कपास, मूंगफली और सोयाबीन शामिल हैं।",
        "Kharif performance is closely tied to monsoon distribution, reservoir storage, and agricultural GDP growth across rainfed and irrigated regions.",
    ),
    (
        re.compile(r"\b(?:free\s+trade\s+agreement|\bfta\b|trade\s+pact|tariff[\s-]rate\s+quota)\b", re.I),
        "FTA",
        "A Free Trade Agreement (FTA) is a bilateral or regional pact under which partner economies progressively reduce or eliminate customs duties and non-tariff barriers on mutually agreed goods and services, while maintaining independent external tariffs toward non-members.",
        "मुक्त व्यापार समझौता (FTA) एक द्विपक्षीय या क्षेत्रीय समझौता है, जिसके तहत भागीदार अर्थव्यवस्थाएं परस्पर सहमत वस्तुओं और सेवाओं पर सीमा शुल्क और गैर-शुल्क बाधाओं को चरणबद्ध रूप से कम या समाप्त करती हैं, जबकि गैर-सदस्य देशों के लिए अपनी स्वतंत्र शुल्क दरें बनाए रखती हैं।",
        "FTAs expand market access for Indian agricultural, processed food, MSME, and manufacturing exporters while strengthening global supply-chain integration.",
    ),
    (
        re.compile(r"\b(?:steel\s+slag|slag[\s-]based\s+road|crri|central\s+road\s+research)\b", re.I),
        "STEEL_SLAG_ROAD",
        "Steel slag road technology, developed by CSIR-Central Road Research Institute (CSIR-CRRI), processes industrial steel-plant waste (processed steel slag aggregates) to replace natural stone aggregates in road construction, improving road durability while reducing quarrying and industrial waste.",
        "स्टील स्लैग सड़क प्रौद्योगिकी को सीएसआईआर-केंद्रीय सड़क अनुसंधान संस्थान (CSIR-CRRI) द्वारा विकसित किया गया है। इसमें इस्पात संयंत्रों के अपशिष्ट (प्रसंस्कृत स्लैग) का उपयोग प्राकृतिक पत्थरों के विकल्प के रूप में सड़क निर्माण में किया जाता है, जिससे सड़क की मजबूती बढ़ती है और औद्योगिक कचरा कम होता है।",
        "Converting industrial slag into durable road material advances circular-economy infrastructure and lowers environmental impact from natural aggregate mining.",
    ),
    (
        re.compile(r"\b(?:gi\s+tag|geographical\s+indication)\b", re.I),
        "GI_TAG",
        "A Geographical Indication (GI) tag is an intellectual property right granted under the Geographical Indications of Goods (Registration and Protection) Act, 1999 to products possessing distinct qualities or reputation linked to a specific geographical origin. It is valid for 10 years and renewable.",
        "भौगोलिक संकेतक (GI) टैग 'वस्तुओं का भौगोलिक संकेतक (पंजीकरण और संरक्षण) अधिनियम, 1999' के तहत उन उत्पादों को दिया जाने वाला बौद्धिक संपदा अधिकार है, जिनकी विशिष्ट गुणवत्ता या पहचान किसी विशेष भौगोलिक क्षेत्र से जुड़ी होती है। यह 10 वर्षों के लिए वैध होता है और नवीकरणीय है।",
        "GI registration protects local farmers and artisans from imitation, supports premium pricing, and boosts export recognition of regional farm produce.",
    ),
    (
        re.compile(r"\b(?:repo\s+rate|monetary\s+policy\s+committee|\bmpc\b|reverse\s+repo|crr|slr)\b", re.I),
        "MONETARY_POLICY",
        "The Monetary Policy Committee (MPC), a six-member statutory body under Section 45ZB of the RBI Act, 1934 chaired by the RBI Governor, sets the policy Repo Rate (the rate at which RBI lends short-term funds to commercial banks) to keep CPI inflation within the 4% (±2%) target band while supporting growth.",
        "मौद्रिक नीति समिति (MPC) भारतीय रिज़र्व बैंक अधिनियम, 1934 की धारा 45ZB के तहत छह-सदस्यीय वैधानिक निकाय है, जिसकी अध्यक्षता आरबीआई गवर्नर करते हैं। यह खुदरा मुद्रास्फीति को 4% (±2%) के लक्ष्य में रखने और आर्थिक विकास को समर्थन देने के लिए रेपो दर (वह दर जिस पर आरबीआई बैंकों को अल्पकालिक ऋण देता है) तय करती है।",
        "Policy rate decisions directly influence agricultural credit interest rates, rural investment costs, and food-inflation stability.",
    ),
    (
        re.compile(r"\b(?:micro[\s-]irrigation|drip\s+irrigation|sprinkler|per\s+drop\s+more\s+crop|pmksy)\b", re.I),
        "MICRO_IRRIGATION",
        "Micro-irrigation (drip and sprinkler systems) delivers water directly to the crop root zone at controlled pressure and intervals, minimizing evaporation and conveyance losses compared to flood irrigation and improving water-use efficiency and nutrient uptake (fertigation).",
        "सूक्ष्म सिंचाई (ड्रिप और स्प्रिंकलर प्रणाली) नियंत्रित दबाव और अंतराल पर सीधे फसल के जड़ क्षेत्र में पानी पहुंचाती है। इससे पारंपरिक सिंचाई की तुलना में वाष्पीकरण और जल हानि कम होती है तथा जल-उपयोग दक्षता और उर्वरक अवशोषण (फर्टिगेशन) में सुधार होता है।",
        "Expanding micro-irrigation is essential for conserving groundwater, raising per-hectare crop productivity, and building drought resilience.",
    ),
    (
        re.compile(r"\b(?:competition\s+commission|\bcci\b|anti[\s-]competitive|cartel)\b", re.I),
        "CCI",
        "The Competition Commission of India (CCI) is a statutory market regulator established under the Competition Act, 2002 to eliminate practices having adverse effects on competition, promote fair market conduct, protect consumer interests, and ensure freedom of trade.",
        "भारतीय प्रतिस्पर्धा आयोग (CCI) प्रतिस्पर्धा अधिनियम, 2002 के तहत स्थापित एक वैधानिक बाजार नियामक है, जिसका उद्देश्य प्रतिस्पर्धा पर प्रतिकूल प्रभाव डालने वाली प्रथाओं को रोकना, निष्पक्ष व्यापार को बढ़ावा देना और उपभोक्ता हितों की रक्षा करना है।",
        "Effective competition enforcement prevents market monopolies, ensures fair pricing across supply chains, and strengthens investor confidence.",
    ),
    (
        re.compile(r"\b(?:apeda|agricultural\s+and\s+processed\s+food|agri[\s-]export|farm\s+export)\b", re.I),
        "APEDA_EXPORT",
        "The Agricultural and Processed Food Products Export Development Authority (APEDA), under the Ministry of Commerce and Industry, promotes India's exports of scheduled agro-products (including Basmati rice, fruits, vegetables, and processed foods) through quality standards, traceability, and market linkages.",
        "कृषि एवं प्रसंस्कृत खाद्य उत्पाद निर्यात विकास प्राधिकरण (APEDA), वाणिज्य एवं उद्योग मंत्रालय के अधीन कार्यरत एक वैधानिक निकाय है, जो गुणवत्ता मानकों, ट्रेसबिलिटी और बाजार जुड़ाव के माध्यम से भारत के अनुसूचित कृषि और प्रसंस्कृत खाद्य उत्पादों के निर्यात को बढ़ावा देता है।",
        "Stronger agri-export logistics and compliance directly increase farmer realization and India's share in global food trade.",
    ),
    (
        re.compile(r"\b(?:niti\s+aayog|aspirational\s+district|cooperative\s+federalism)\b", re.I),
        "NITI_AAYOG",
        "NITI Aayog (National Institution for Transforming India), established on 1 January 2015 replacing the Planning Commission, serves as the Government of India's apex public-policy think tank promoting cooperative and competitive federalism through evidence-based policy frameworks.",
        "नीति आयोग (राष्ट्रीय भारत परिवर्तन संस्थान), जिसकी स्थापना 1 जनवरी 2015 को योजना आयोग के स्थान पर की गई थी, भारत सरकार का सर्वोच्च नीतिगत थिंक टैंक है, जो साक्ष्य-आधारित नीतियों के माध्यम से सहकारी और प्रतिस्पर्धी संघवाद को बढ़ावा देता है।",
        "Policy frameworks and performance indices developed by NITI Aayog guide state-level governance reforms and targeted regional development.",
    ),
    (
        re.compile(r"\b(?:soil\s+health|organic\s+farming|natural\s+farming|bio[\s-]?fertiliz|nano\s+urea)\b", re.I),
        "SOIL_HEALTH",
        "Balanced soil nutrient management assesses macro-nutrients (Nitrogen, Phosphorus, Potassium — NPK), secondary nutrients, and micronutrients alongside soil pH and organic carbon so farmers apply precise fertilizer doses without degrading long-term soil fertility.",
        "संतुलित मृदा पोषक तत्व प्रबंधन के अंतर्गत मुख्य पोषक तत्वों (नाइट्रोजन, फॉस्फोरस, पोटाश — NPK), द्वितीयक व सूक्ष्म पोषक तत्वों तथा मृदा पीएच और जैविक कार्बन का परीक्षण किया जाता है, ताकि किसान मिट्टी की उर्वरता बनाए रखते हुए सटीक उर्वरक मात्रा का उपयोग कर सकें।",
        "Scientific nutrient management lowers input costs for farmers, prevents soil degradation, and sustains long-term crop yields.",
    ),
    (
        re.compile(r"\b(?:farmer\s+producer\s+organi[sz]ation|\bfpo\b|cooperative|pacs|e[\s-]?nam)\b", re.I),
        "FPO_MARKETING",
        "Farmer Producer Organizations (FPOs) and electronic agricultural markets aggregate small and marginal farmers into collectives, improving their bargaining power for bulk input procurement, storage, grading, and direct institutional market access.",
        "किसान उत्पादक संगठन (FPO) और इलेक्ट्रॉनिक कृषि बाजार छोटे एवं सीमांत किसानों को सामूहिक रूप से जोड़ते हैं, जिससे थोक कृषि आदान खरीद, भंडारण, ग्रेडिंग और सीधे बाजार पहुंच में उनकी मोलभाव क्षमता बढ़ती है।",
        "Collective aggregation helps smallholders overcome fragmented landholdings and capture a larger share of the consumer rupee.",
    ),
]

_CONCEPT_IMPORTANCE_HI: Dict[str, str] = {
    "MSP": "MSP किसानों को आय सुरक्षा प्रदान करता है, तिलहन और दलहन की ओर फसल विविधीकरण को प्रोत्साहित करता है और खाद्य सुरक्षा हेतु सार्वजनिक खरीद को मजबूत बनाता है।",
    "RABI_CROPS": "स्थिर रबी उत्पादन और मूल्य समर्थन ग्रामीण आय, खाद्य तेल आत्मनिर्भरता और राष्ट्रीय बफर स्टॉक को सुदृढ़ करते हैं।",
    "KHARIF_CROPS": "खरीफ फसलों का प्रदर्शन मानसून वितरण, जलाशय भंडारण और कृषि जीडीपी वृद्धि से सीधे जुड़ा होता है।",
    "FTA": "मुक्त व्यापार समझौते भारतीय कृषि, प्रसंस्कृत खाद्य, MSME और विनिर्माण निर्यातकों के लिए वैश्विक बाजार पहुंच बढ़ाते हैं।",
    "STEEL_SLAG_ROAD": "औद्योगिक स्लैग का टिकाऊ सड़क निर्माण में उपयोग चक्रीय अर्थव्यवस्था को बढ़ावा देता है और प्राकृतिक खनन का पर्यावरणीय प्रभाव कम करता है।",
    "GI_TAG": "GI पंजीकरण स्थानीय किसानों और कारीगरों को नकल से बचाता है, बेहतर मूल्य दिलाता है और क्षेत्रीय उत्पादों की निर्यात पहचान बढ़ाता है।",
    "MONETARY_POLICY": "नीतिगत ब्याज दरों के निर्णय कृषि ऋण की ब्याज दर, ग्रामीण निवेश लागत और खाद्य मुद्रास्फीति स्थिरता को प्रभावित करते हैं।",
    "MICRO_IRRIGATION": "सूक्ष्म सिंचाई का विस्तार भूजल संरक्षण, प्रति हेक्टेयर उत्पादकता बढ़ाने और सूखा सहनशीलता के लिए आवश्यक है।",
    "CCI": "प्रभावी प्रतिस्पर्धा विनियमन एकाधिकार को रोकता है, आपूर्ति श्रृंखला में निष्पक्ष मूल्य सुनिश्चित करता है और निवेशक विश्वास बढ़ाता है।",
    "APEDA_EXPORT": "मजबूत कृषि-निर्यात लॉजिस्टिक्स और मानक अनुपालन किसानों की आय तथा वैश्विक खाद्य व्यापार में भारत की हिस्सेदारी बढ़ाते हैं।",
    "NITI_AAYOG": "नीति आयोग द्वारा तैयार नीतिगत ढांचे और सूचकांक राज्य-स्तरीय शासन सुधारों और लक्षित क्षेत्रीय विकास का मार्गदर्शन करते हैं।",
    "SOIL_HEALTH": "वैज्ञानिक पोषक तत्व प्रबंधन किसानों की लागत घटाता है, मृदा क्षरण रोकता है और दीर्घकालिक फसल उपज सुनिश्चित करता है।",
    "FPO_MARKETING": "सामूहिक एकत्रीकरण छोटे किसानों को बेहतर मूल्य दिलाने और कृषि विपणन में उनकी भागीदारी बढ़ाने में सहायक है।",
}


def detect_educational_category(item: Dict[str, Any]) -> str:
    """Classify a news item into a topic category for adaptive educational depth."""
    explicit = str(item.get("category") or "").strip().lower()
    text = " ".join([
        str(item.get("headline_en") or ""),
        str(item.get("summary_en") or ""),
        " ".join(str(k) for k in (item.get("key_points_en") or [])),
        str(item.get("raw_facts") or ""),
    ])
    for cat, rx in _CATEGORY_PATTERNS:
        if rx.search(text):
            return cat
    if "agri" in explicit:
        return "agriculture"
    if "econ" in explicit or "bank" in explicit:
        return "economy_banking"
    if "sci" in explicit or "tech" in explicit:
        return "science_tech"
    if "env" in explicit:
        return "environment"
    if "def" in explicit:
        return "defence"
    if "int" in explicit:
        return "international"
    if "pol" in explicit:
        return "polity_governance"
    return "general"


def match_concept_explainer(text: str) -> Optional[Dict[str, str]]:
    """Find the best authoritative bilingual concept explainer for *text*."""
    if not text:
        return None
    for rx, key, en_txt, hi_txt, imp_en in CONCEPT_KNOWLEDGE_BASE:
        if rx.search(text):
            return {
                "concept_key": key,
                "concept_en": en_txt,
                "concept_hi": hi_txt,
                "importance_en": imp_en,
                "importance_hi": _CONCEPT_IMPORTANCE_HI.get(key, ""),
            }
    return None


# --------------------------------------------------------------------------- #
# 3. Claim-to-Source Traceability & Event Date vs Publication Date Separation
# --------------------------------------------------------------------------- #
_CLAIM_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("money", re.compile(r"(?:₹|Rs\.?|INR|USD|\$)\s*[\d,]+(?:\.\d+)?(?:\s*(?:crore|lakh|billion|million|trillion|thousand))?", re.I)),
    ("percentage", re.compile(r"\b\d+(?:\.\d+)?\s*%")),
    ("quantity", re.compile(r"\b\d+(?:,\d+)*(?:\.\d+)?\s*(?:lakh|crore|million|billion|tonnes?|MT|LMT|hectares?|km|MW|GW|quintal|per\s+quintal)\b", re.I)),
    ("date", re.compile(
        r"\b(?:\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+\d{4}|"
        r"(?:January|February|March|April|May|June|July|August|September|October|November|December|"
        r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\s+\d{1,2},?\s+\d{4}|"
        r"20\d{2}[-–]\d{2,4})\b", re.I)),
]


def _extract_event_date(text: str) -> str:
    """Extract an explicit event/season date mentioned in the story text (separate from published_at)."""
    if not text:
        return ""
    m = _CLAIM_PATTERNS[3][1].search(text)
    return m.group(0).strip() if m else ""


def extract_claim_traceability(item: Dict[str, Any]) -> Dict[str, Any]:
    """Map verified claims in the story back to source evidence and separate event_date vs published_at."""
    src = item.get("source") if isinstance(item.get("source"), dict) else {}
    source_name = str(src.get("name") or item.get("source_name") or "").strip()
    source_url = str(src.get("url") or item.get("source_url") or item.get("link") or "").strip()
    published_at = str(item.get("published_at") or src.get("published_at") or "").strip()

    ev_parts = [
        str(item.get("headline_en") or ""),
        str(item.get("raw_facts") or ""),
        str((item.get("article_evidence") or {}).get("body_excerpt") or "") if isinstance(item.get("article_evidence"), dict) else "",
        " ".join(str(k) for k in (item.get("key_points_en") or [])),
    ]
    evidence_blob = " ".join(p for p in ev_parts if p).lower()
    story_text = " ".join([
        str(item.get("headline_en") or ""),
        " ".join(str(k) for k in (item.get("key_points_en") or [])),
        str(item.get("detailed_explanation_en") or ""),
    ])

    claims: List[Dict[str, Any]] = []
    seen = set()
    for ctype, rx in _CLAIM_PATTERNS:
        for mo in rx.finditer(story_text):
            val = mo.group(0).strip()
            norm = re.sub(r"\s+", "", val.lower())
            if norm in seen:
                continue
            seen.add(norm)
            grounded = norm in re.sub(r"\s+", "", evidence_blob)
            claims.append({
                "type": ctype,
                "value": val,
                "grounded_in_evidence": grounded,
                "source_name": source_name,
                "source_url": source_url,
            })

    event_date = str(item.get("event_date") or "").strip() or _extract_event_date(story_text)
    grounded_count = sum(1 for c in claims if c["grounded_in_evidence"])
    return {
        "source_name": source_name,
        "source_url": source_url,
        "published_at": published_at,
        "event_date": event_date,
        "total_claims": len(claims),
        "grounded_claims": grounded_count,
        "claims": claims[:15],
    }


# --------------------------------------------------------------------------- #
# 4. Adaptive Educational Article Synthesis
# --------------------------------------------------------------------------- #
def _is_headline_echo(text: str, headline: str) -> bool:
    if not text or not headline:
        return False
    t = re.sub(r"[^0-9a-z\u0900-\u097f]+", " ", text.lower()).strip()
    h = re.sub(r"[^0-9a-z\u0900-\u097f]+", " ", headline.lower()).strip()
    if not t or not h:
        return False
    if t == h or h in t and len(t) - len(h) < 15:
        return True
    t_words = set(t.split())
    h_words = set(h.split())
    if not t_words or not h_words:
        return False
    overlap = len(t_words & h_words) / max(1, len(t_words))
    return overlap >= 0.85 and len(t_words) <= len(h_words) + 3


def _static_gk_context(item: Dict[str, Any]) -> Tuple[str, str]:
    """Pull 1-2 authoritative institutional background sentences from static_facts / static_gk_db."""
    sf = item.get("static_facts") if isinstance(item.get("static_facts"), dict) else {}
    pairs = sf.get("pairs") if isinstance(sf.get("pairs"), list) else []
    en_bits: List[str] = []
    hi_bits: List[str] = []
    for p in pairs[:2]:
        if isinstance(p, dict):
            e = clean_explanation_text(str(p.get("en") or ""))
            h = clean_explanation_text(str(p.get("hi") or ""))
            if e and not e.lower().startswith("exam fact"):
                en_bits.append(e.rstrip(".") + ".")
                if h and DEVANAGARI_RE.search(h):
                    hi_bits.append(h.rstrip("।. ") + "।")
    if en_bits:
        return " ".join(en_bits), " ".join(hi_bits)

    # Fallback: query static_gk_db directly for matched entities
    try:
        from pipeline.static_gk_db import match_static_gk
        text = " ".join([
            str(item.get("headline_en") or ""),
            str(item.get("summary_en") or ""),
            " ".join(str(k) for k in (item.get("key_points_en") or [])),
        ])
        matched = match_static_gk(text)
        if isinstance(matched, dict):
            for p in (matched.get("pairs") or [])[:2]:
                if isinstance(p, dict):
                    e = clean_explanation_text(str(p.get("en") or ""))
                    h = clean_explanation_text(str(p.get("hi") or ""))
                    if e:
                        en_bits.append(e.rstrip(".") + ".")
                    if h and DEVANAGARI_RE.search(h):
                        hi_bits.append(h.rstrip("।. ") + "।")
    except Exception:
        pass
    return " ".join(en_bits), " ".join(hi_bits)


def _extract_important_details(item: Dict[str, Any], traceability: Dict[str, Any]) -> Tuple[str, str]:
    """Summarize verified key facts (figures, dates, entities, source) cleanly."""
    parts_en: List[str] = []
    parts_hi: List[str] = []

    claims = traceability.get("claims") or []
    vals = [c["value"] for c in claims if c.get("grounded_in_evidence")][:4]
    if vals:
        joined = ", ".join(vals)
        parts_en.append(f"Verified figures/dates: {joined}.")
        parts_hi.append(f"सत्यापित आंकड़े/तिथियां: {joined}।")

    src_name = traceability.get("source_name") or ""
    ev_date = traceability.get("event_date") or ""
    if ev_date and ev_date not in " ".join(vals):
        parts_en.append(f"Reference period/date: {ev_date}.")
        parts_hi.append(f"संदर्भ अवधि/तिथि: {ev_date}।")
    if src_name:
        parts_en.append(f"Primary reporting source: {src_name}.")
        parts_hi.append(f"प्राथमिक स्रोत: {src_name}।")

    return " ".join(parts_en), " ".join(parts_hi)


def build_educational_llm_prompt(item: Dict[str, Any], category: str) -> str:
    """Build a strict, evidence-grounded educational writing prompt for optional LLM synthesis."""
    hl = strip_scraping_artifacts(str(item.get("headline_en") or ""))
    facts = strip_scraping_artifacts(str(item.get("raw_facts") or item.get("summary_en") or ""))[:1800]
    return (
        "You are a Senior Educational Content Writer for Agri Learning Point (UPSSSC AGTA, IBPS AFO, NABARD, FCI, ICAR).\n"
        f"Topic Category: {category}\n"
        "Transform the verified news below into structured bilingual educational study notes.\n"
        "STRICT RULES:\n"
        "1. Teach the topic clearly: News + Explanation + Subject Knowledge + Examination Understanding.\n"
        "2. Use ONLY verified facts from the evidence below for story-specific numbers, dates, and names. NEVER invent statistics.\n"
        "3. Every section must add new knowledge — never repeat the headline.\n"
        "4. Hindi must be natural, formal competitive-exam Hindi (never literal machine translation).\n"
        "Return ONLY valid JSON with keys: what_happened_en, what_happened_hi, background_context_en, "
        "background_context_hi, understand_concept_en, understand_concept_hi, why_important_en, why_important_hi, "
        "exam_perspective_en, exam_perspective_hi, key_takeaways_en, key_takeaways_hi.\n\n"
        f"HEADLINE: {hl}\n\nVERIFIED EVIDENCE:\n{facts}"
    )


def enrich_item_educational(item: Dict[str, Any]) -> Dict[str, Any]:
    """Enrich a single content item with structured educational depth and claim traceability.

    Mutates and returns *item* cleanly while preserving backward-compatible schema fields
    used by `src/generate_pdf.py` and downstream MCQ generators.
    """
    if not isinstance(item, dict):
        return item

    # 1. Scrub scraping artifacts from core text fields
    for f in ("headline_en", "summary_en", "detailed_explanation_en", "exam_fact_en"):
        if item.get(f):
            cleaned = clean_explanation_text(str(item[f]))
            if cleaned:
                item[f] = cleaned

    if isinstance(item.get("key_points_en"), list):
        item["key_points_en"] = [
            kp for kp in (clean_line(str(k)) for k in item["key_points_en"])
            if kp
        ]

    # Polish Hindi fields with canonical agri/exam glossary
    hl_en = str(item.get("headline_en") or "").lstrip("> ").strip()
    if item.get("headline_hi"):
        item["headline_hi"] = apply_glossary(hl_en, str(item["headline_hi"]))
    if item.get("detailed_explanation_hi"):
        item["detailed_explanation_hi"] = apply_glossary(
            str(item.get("detailed_explanation_en") or hl_en),
            str(item["detailed_explanation_hi"]),
        )
    if isinstance(item.get("key_points_hi"), list):
        kps_en = item.get("key_points_en") or []
        item["key_points_hi"] = [
            apply_glossary(
                kps_en[i] if i < len(kps_en) else hl_en,
                str(kp_hi),
            )
            for i, kp_hi in enumerate(item["key_points_hi"])
        ]

    # 2. Classify category & build traceability
    category = detect_educational_category(item)
    traceability = extract_claim_traceability(item)
    item["educational_category"] = category
    item["claim_traceability"] = traceability
    if traceability.get("event_date"):
        item["event_date"] = traceability["event_date"]
    if traceability.get("published_at") and not item.get("published_at"):
        item["published_at"] = traceability["published_at"]

    # 3. Assemble adaptive educational sections
    kps_en = [str(k).strip() for k in (item.get("key_points_en") or []) if str(k).strip()]
    kps_hi = [str(k).strip() for k in (item.get("key_points_hi") or []) if str(k).strip()]
    det_en = str(item.get("detailed_explanation_en") or "").strip()
    det_hi = str(item.get("detailed_explanation_hi") or "").strip()
    sum_en = str(item.get("summary_en") or "").strip()
    sum_hi = str(item.get("summary_hi") or "").strip()

    # A. What Happened (concise verified event account)
    what_en = det_en or " ".join(kps_en[:2]) or sum_en or hl_en
    what_hi = det_hi or " ".join(kps_hi[:2]) or sum_hi or str(item.get("headline_hi") or "")

    # B. Background / Institutional Context (from verified static_gk_db)
    bg_en, bg_hi = _static_gk_context(item)

    # C. Understand the Concept (from verified concept knowledge base)
    full_search_text = " ".join([hl_en, sum_en, " ".join(kps_en), det_en, str(item.get("raw_facts") or "")])
    concept = match_concept_explainer(full_search_text)
    concept_en = concept["concept_en"] if concept else ""
    concept_hi = concept["concept_hi"] if concept else ""

    # D. Important Details (verified figures/dates/source)
    details_en, details_hi = _extract_important_details(item, traceability)

    # E. Why Is It Important
    why_en = concept["importance_en"] if concept else ""
    why_hi = concept["importance_hi"] if concept else ""

    # F. Examination Perspective
    exam_en, exam_hi = _CATEGORY_EXAM_FOCUS.get(category, _CATEGORY_EXAM_FOCUS["general"])

    # G. Key Takeaways (memory-oriented, never repeating the headline)
    non_echo_kps_en = [k for k in kps_en if not _is_headline_echo(k, hl_en)]
    non_echo_kps_hi = [k for k in kps_hi if not _is_headline_echo(k, str(item.get("headline_hi") or ""))]
    takeaway_en = non_echo_kps_en[-1] if non_echo_kps_en else (details_en or exam_en)
    takeaway_hi = non_echo_kps_hi[-1] if non_echo_kps_hi else (details_hi or exam_hi)

    sections = {
        "category": category,
        "what_happened_en": what_en,
        "what_happened_hi": what_hi,
        "background_context_en": bg_en,
        "background_context_hi": bg_hi,
        "understand_concept_en": concept_en,
        "understand_concept_hi": concept_hi,
        "important_details_en": details_en,
        "important_details_hi": details_hi,
        "why_important_en": why_en,
        "why_important_hi": why_hi,
        "exam_perspective_en": exam_en,
        "exam_perspective_hi": exam_hi,
        "key_takeaways_en": takeaway_en,
        "key_takeaways_hi": takeaway_hi,
    }
    item["educational_sections"] = sections

    # 4. Synthesize enriched detailed_explanation_en/hi (non-repetitive, magazine + exam depth)
    #    Only append genuinely new conceptual/background/exam context not already present.
    enriched_en_parts: List[str] = [what_en.rstrip(".") + "."] if what_en else []
    enriched_hi_parts: List[str] = [what_hi.rstrip("।. ") + "।"] if what_hi else []

    existing_en_low = " ".join(enriched_en_parts).lower()
    if concept_en and concept_en[:40].lower() not in existing_en_low:
        enriched_en_parts.append(f"Concept: {concept_en}")
        if concept_hi:
            enriched_hi_parts.append(f"अवधारणा: {concept_hi}")
    elif bg_en and bg_en[:40].lower() not in existing_en_low:
        enriched_en_parts.append(f"Background: {bg_en}")
        if bg_hi:
            enriched_hi_parts.append(f"पृष्ठभूमि: {bg_hi}")

    if why_en and why_en[:40].lower() not in " ".join(enriched_en_parts).lower():
        enriched_en_parts.append(f"Significance: {why_en}")
        if why_hi:
            enriched_hi_parts.append(f"महत्व: {why_hi}")

    if len(" ".join(enriched_en_parts).split()) < 45 and details_en:
        if details_en[:30].lower() not in " ".join(enriched_en_parts).lower():
            enriched_en_parts.append(details_en)
            if details_hi:
                enriched_hi_parts.append(details_hi)

    item["detailed_explanation_en"] = " ".join(enriched_en_parts).strip()
    if enriched_hi_parts and any(DEVANAGARI_RE.search(p) for p in enriched_hi_parts):
        item["detailed_explanation_hi"] = apply_glossary(
            item["detailed_explanation_en"],
            " ".join(enriched_hi_parts).strip(),
        )

    # 5. Prevent headline-echo in exam_fact_en/hi (used in Static GK box)
    ef_en = str(item.get("exam_fact_en") or "").strip()
    if not ef_en or _is_headline_echo(ef_en, hl_en):
        if bg_en:
            item["exam_fact_en"] = bg_en.split(". ")[0].rstrip(".") + "."
            if bg_hi:
                item["exam_fact_hi"] = bg_hi.split("। ")[0].rstrip("।. ") + "।"
        elif details_en:
            item["exam_fact_en"] = details_en
            if details_hi:
                item["exam_fact_hi"] = details_hi
        elif takeaway_en and not _is_headline_echo(takeaway_en, hl_en):
            item["exam_fact_en"] = takeaway_en
            if takeaway_hi:
                item["exam_fact_hi"] = takeaway_hi

    return item


def enrich_edition_educational(content: Dict[str, Any]) -> Dict[str, Any]:
    """Apply educational enrichment across all primary and reserve items in a content payload."""
    if not isinstance(content, dict):
        return content
    for key in ("items", "reserve_items"):
        items = content.get(key)
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    enrich_item_educational(it)
    return content
