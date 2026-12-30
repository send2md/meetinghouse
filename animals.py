"""Animal names for groups.

When a group splits, the software names each new half after an animal from
the part of the world where its Members live: Group AAB might become "the
Puffins". No two groups share a name. A group can choose another name later
with a Rules Vote of its own Members (decision kind "group_name"). Group A,
all of Meetinghouse, is always "People", and no other group can take that name.

Names are written to the public log ("group_named"), and the site reads
them back from there (persistence.GroupNames).
"""

from __future__ import annotations

import hashlib
import re

# Plural names, so a group is "the Puffins". Each name appears only once.
ANIMALS = {
    "arctic": ["Polar Bears", "Narwhals", "Walruses", "Snowy Owls", "Arctic Foxes", "Muskoxen", "Belugas", "Ptarmigans",
               "Lemmings", "Caribou"],
    "alaska_canada": ["Moose", "Grizzlies", "Wolverines", "Lynxes", "Loons", "Bald Eagles", "Beavers", "Ravens", "Orcas",
                      "Porcupines"],
    "pacific_northwest": ["Salmon", "Sea Otters", "Banana Slugs", "Elk", "Steller's Jays", "Black Bears", "Harbor Seals",
                          "Ospreys", "Cougars", "Pikas"],
    "california_southwest": ["Roadrunners", "Condors", "Coyotes", "Jackrabbits", "Gila Monsters", "Quail", "Sea Lions",
                             "Bighorns", "Hummingbirds", "Desert Tortoises"],
    "rockies_plains": ["Bison", "Pronghorns", "Prairie Dogs", "Golden Eagles", "Mountain Goats", "Meadowlarks", "Badgers",
                       "Mule Deer", "Marmots", "Sage Grouse"],
    "texas_gulf": ["Armadillos", "Mockingbirds", "Javelinas", "Horned Lizards", "Ocelots", "Whooping Cranes", "Scissortails",
                   "Bobcats", "Ringtails", "Brown Pelicans"],
    "midwest": ["Cardinals", "Timber Wolves", "White-tailed Deer", "Sandhill Cranes", "Walleyes", "Muskrats", "Red Foxes",
                "Monarchs", "Bullfrogs", "Chickadees"],
    "southeast": ["Alligators", "Manatees", "Great Blue Herons", "Possums", "Red Wolves", "Egrets", "Box Turtles",
                  "Painted Buntings", "Panthers", "Fiddler Crabs"],
    "northeast": ["Puffins", "Lobsters", "Raccoons", "Blue Jays", "Chipmunks", "Brook Trout", "Snapping Turtles", "Fishers",
                  "Wild Turkeys", "Barred Owls"],
    "caribbean": ["Flamingos", "Parrots", "Iguanas", "Sea Turtles", "Coquis", "Manta Rays", "Hutias", "Frigatebirds",
                  "Dolphins", "Bananaquits"],
    "mexico_central_america": ["Jaguars", "Quetzals", "Toucans", "Axolotls", "Howler Monkeys", "Tapirs", "Coatis", "Macaws",
                               "Sloths", "Kinkajous"],
    "amazon_andes_north": ["Capybaras", "Pink Dolphins", "Harpy Eagles", "Poison Frogs", "Tamarins", "Piranhas",
                           "Giant Otters", "Hoatzins", "Spider Monkeys", "Caimans"],
    "southern_cone": ["Andean Condors", "Llamas", "Guanacos", "Rheas", "Magellanic Penguins", "Vicunas", "Pumas", "Maras",
                      "Chinchillas", "Right Whales"],
    "northern_europe": ["Reindeer", "Red Squirrels", "Hedgehogs", "Otters", "Capercaillies", "Grey Seals", "Common Cranes",
                        "Pine Martens", "Stoats", "Sea Eagles"],
    "western_europe": ["Hares", "Storks", "Robins", "Wild Boars", "Kingfishers", "European Badgers", "Barn Owls", "Roe Deer",
                       "Nightingales", "Dormice"],
    "southern_europe": ["Ibexes", "Wall Lizards", "Bee-eaters", "Griffon Vultures", "Hoopoes", "Mouflons", "Swifts",
                        "Chamois", "Monk Seals", "Iberian Lynxes"],
    "eastern_europe": ["Wisents", "Brown Bears", "Sturgeons", "Golden Jackals", "Dalmatian Pelicans", "Saker Falcons",
                       "Hamsters", "Ural Owls", "Eurasian Beavers", "Grey Wolves"],
    "north_africa": ["Fennecs", "Camels", "Barbary Macaques", "Ibises", "Jerboas", "Addaxes", "Sand Cats", "Dorcas Gazelles",
                     "Lanner Falcons", "Desert Hedgehogs"],
    "west_africa": ["Chimpanzees", "Pangolins", "Hippos", "Forest Elephants", "Grey Parrots", "Bongos", "Mandrills",
                    "Crocodiles", "Turacos", "Red River Hogs"],
    "east_africa": ["Lions", "Giraffes", "Zebras", "Cheetahs", "Wildebeest", "Elephants", "Rhinos", "Gorillas", "Ostriches",
                    "Crowned Cranes"],
    "southern_africa": ["Meerkats", "Springboks", "African Penguins", "Leopards", "Kudus", "Secretary Birds", "Wild Dogs",
                        "Warthogs", "Elands", "Lemurs"],
    "middle_east": ["Oryxes", "Caracals", "Hyraxes", "Sunbirds", "Arabian Leopards", "Sand Gazelles", "Bulbuls", "Onagers",
                    "Houbaras", "Nubian Ibexes"],
    "south_asia": ["Tigers", "Peacocks", "Asian Elephants", "Mongooses", "Langurs", "One-horned Rhinos", "Cobras",
                   "Sloth Bears", "Blackbucks", "Mynas"],
    "east_asia": ["Pandas", "Red-crowned Cranes", "Snow Monkeys", "Tanukis", "Golden Pheasants", "Koi", "Sika Deer",
                  "Magpies", "Red Pandas", "Mandarin Ducks"],
    "southeast_asia": ["Orangutans", "Tarsiers", "Hornbills", "Komodo Dragons", "Gibbons", "Sun Bears", "Proboscis Monkeys",
                       "Malayan Tapirs", "Clouded Leopards", "Geckos"],
    "central_north_asia": ["Saigas", "Amur Tigers", "Bactrian Camels", "Steppe Eagles", "Sables", "Przewalski's Horses",
                           "Baikal Seals", "Manuls", "Siberian Cranes", "Yaks"],
    "australia": ["Kangaroos", "Koalas", "Wombats", "Platypuses", "Emus", "Kookaburras", "Echidnas", "Cockatoos", "Quokkas",
                  "Lyrebirds"],
    "new_zealand": ["Kiwis", "Keas", "Tuis", "Kakapos", "Tuataras", "Fantails", "Pukekos", "Little Penguins",
                    "Hector's Dolphins", "Moreporks"],
    "pacific_islands": ["Fruit Bats", "Coconut Crabs", "Green Turtles", "Reef Sharks", "Clownfish", "Nenes", "Albatrosses",
                        "Parrotfish", "Octopuses", "Humpbacks"],
    "world": ["Swallows", "Herons", "Owls", "Foxes", "Bees", "Butterflies", "Dragonflies", "Sparrows", "Geese", "Whales"],
}

_ALL = [name for names in ANIMALS.values() for name in names]
assert len(_ALL) == len({n.lower() for n in _ALL}), "an animal is listed twice"

WHOLE_MEETING = "People"  # Group A's name, fixed

NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z '\-]{1,29}")


def Region(lat, lon):
    """Which list of animals fits a place."""
    if lat > 66:
        return "arctic"
    if -170 <= lon <= -50 and lat >= 7:  # North America
        if lat < 24 and lon > -88:
            return "caribbean"
        if lat < 25:
            return "mexico_central_america"
        if lat > 55:
            return "alaska_canada"
        if lon < -115:
            return "pacific_northwest" if lat >= 42 else "california_southwest"
        if lon < -103 and lat < 37:
            return "california_southwest"
        if lon < -95:
            return "rockies_plains" if lat >= 37 else "texas_gulf"
        if lat < 33 and lon < -88:
            return "texas_gulf"
        if lon < -80 and lat >= 37:
            return "midwest"
        return "southeast" if lat < 37 else "northeast"
    if -82 <= lon <= -34 and -56 <= lat < 13:  # South America
        return "amazon_andes_north" if lat > -15 else "southern_cone"
    if -25 <= lon <= 45 and 35 <= lat <= 72:  # Europe
        if lat > 54:
            return "northern_europe"
        if lat < 44:
            return "southern_europe"
        return "western_europe" if lon < 15 else "eastern_europe"
    if 34 <= lon <= 63 and 12 <= lat < 42:
        return "middle_east"
    if -20 <= lon <= 52 and -36 <= lat < 37:  # Africa
        if lat > 18:
            return "north_africa"
        if lon < 15 and lat > -5:
            return "west_africa"
        return "east_africa" if lat > -12 else "southern_africa"
    if 60 <= lon <= 92 and 5 <= lat < 37:
        return "south_asia"
    if 100 <= lon <= 150 and 20 <= lat <= 55:
        return "east_asia"
    if 92 <= lon <= 141 and -11 <= lat < 23:
        return "southeast_asia"
    if 45 <= lon <= 180 and 37 <= lat <= 66:
        return "central_north_asia"
    if 112 <= lon <= 155 and -45 <= lat <= -10:
        return "australia"
    if 165 <= lon <= 179.9 and -48 <= lat <= -34:
        return "new_zealand"
    if lon >= 130 or lon <= -130:
        return "pacific_islands"
    return "world"


def Pick(group, lat, lon, taken):
    """An animal for `group`, from its part of the world, that no other group has.
    The same group and place always start from the same animal."""
    taken = {t.lower() for t in taken}
    names = ANIMALS[Region(lat, lon)]
    start = int(hashlib.sha256(group.encode()).hexdigest(), 16) % len(names)
    for name in names[start:] + names[:start] + ANIMALS["world"]:
        if name.lower() not in taken:
            return name
    n = 2
    while f"{names[start]} {n}".lower() in taken:
        n += 1
    return f"{names[start]} {n}"


def CheckName(name, taken):
    """Tidy a proposed group name, or raise ValueError saying why it won't do."""
    name = " ".join((name or "").split())
    if not NAME_PATTERN.fullmatch(name):
        raise ValueError("A group's name is 2 to 30 letters, and may have spaces, hyphens and apostrophes.")
    if name.lower() == WHOLE_MEETING.lower():
        raise ValueError(f"{WHOLE_MEETING} is the name of Group A, all of Meetinghouse.")
    if name.lower() in {t.lower() for t in taken}:
        raise ValueError(f"The {name} is already taken: each animal is used by only one group, ever.")
    return name


def Centre(points):
    """The middle of [(lat, lon, weight)], or None."""
    total = sum(w for _, _, w in points)
    if not total:
        return None
    return (sum(la * w for la, _, w in points) / total, sum(lo * w for _, lo, w in points) / total)
