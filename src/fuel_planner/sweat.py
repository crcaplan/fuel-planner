"""Estimate sweat sodium from symptoms, for athletes without a lab or patch test.

The nine signs and their three levels follow the "Sodium Chart" published by sports dietitian
Meghann Featherstun (https://www.featherstonenutrition.com/sodium/), as do the low, average and
high sodium figures. The chart doesn't give a number for each level: placing answers on a sliding
scale between those figures, and SWEAT_SCALE below, are this app's own choices.
"""

SOURCE = "https://www.featherstonenutrition.com/sodium/"
SODIUM = (350, 900, 1800)      # mg per litre of sweat for all-first, all-middle and all-last answers
SWEAT_SCALE = (0.7, 1.0, 1.4)  # multiplies the default sweat rate until there's a weigh-in

QUESTIONS = [
    ("amount", "How much do you sweat?", ("Barely glistening", "A moderate amount", "Drenched")),
    ("heat", "How do you handle heat and humidity?", ("Well", "Okay, but I don't love it", "Badly, I feel terrible")),
    ("thirst", "How thirsty do you get?", ("Normal", "Extra thirsty", "Excessively thirsty")),
    ("salt", "Do you see dried salt on your skin or clothes?", ("None", "A little or some", "A lot")),
    ("headache", "Do you get headaches afterward?", ("No", "Sometimes", "Often")),
    ("gut", "Do you get nausea, vomiting, diarrhea or stomach cramps?", ("No", "Occasionally", "Often")),
    ("cramps", "Do your muscles cramp?", ("No", "Sometimes", "Often")),
    ("dizzy", "Do you feel dizzy or lightheaded?", ("No", "Sometimes", "Often")),
    ("sting", "Does your sweat taste salty or sting your eyes?", ("Never", "Sometimes", "Always")),
]


def estimate(answers):
    """Sodium in mg per litre, to the nearest 50, from {question: 0, 1 or 2}."""
    level = sum(answers[key] for key, _, _ in QUESTIONS) / len(QUESTIONS)
    low = min(int(level), 1)
    value = SODIUM[low] + (SODIUM[low + 1] - SODIUM[low]) * (level - low)
    return int(50 * round(value / 50))
