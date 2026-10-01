import glob
import os
import re
import zipfile
from typing import Union
from urllib.parse import urlparse

import bs4
import requests
from biothings.utils.common import open_anyfile
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .umls_secret import UMLS_API_KEY

try:
    from biothings import config
    logger = config.logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)


SAB_MAPPING = {
    'NCI': 'nci',
    'MSH': 'mesh',
    'SNOMEDCT_US': 'snomed',
    'ICD10CM': 'icd10cm',
    'ICD10': 'icd10',
    'ICD10AM': 'icd10am',
    'ICD9CM': 'icd9cm'
}
DISEASE_SEMANTIC_TYPES = {
    "Disease or Syndrome",
    "Congenital Abnormality",
    "Acquired Abnormality",
    "Injury or Poisoning",
    "Pathologic Function",
    "Mental or Behavioral Dysfunction",
    "Cell or Molecular Dysfunction",
    "Anatomical Abnormality",
    "Neoplastic Process",
}
PHENOTYPE_SEMANTIC_TYPES = {
    "Finding",
    "Laboratory or Test Result",
    "Sign or Symptom",
    "Organism Attribute",
}
WANTED_LAT = 'ENG'
TS_MAPPING = {
    'P': 'preferred',
    'S': 'non-preferred'
}
API_ENDPOINT = 'http://mydisease.info/v1/query'
# POST bodies over ~10 KB intermittently get a 500 from mydisease.info
QUERY_BATCH_SIZE = 500
REQUEST_TIMEOUT = 60
WANTED_SEMANTIC_TYPES = DISEASE_SEMANTIC_TYPES | PHENOTYPE_SEMANTIC_TYPES


class ParserException(Exception):
    pass


def unlist_and_deduplicate(input_list):
    s = set(input_list)
    if not s:
        raise ParserException("Expected at least one value to deduplicate.")
    if len(s) == 1:
        return s.pop()
    return list(s)


def paginate(input_list: list, p: int):
    for idx in range(0, len(input_list), p):
        yield input_list[idx:idx + p]


def parse_mrsty(archive_path, data_path: Union[str, bytes]) -> set:
    cuis = set()  # make sure they are unique
    with open_anyfile((archive_path, data_path), 'r') as f:
        for line in f:
            cui, _, _, sty = line.rstrip('\n').split('|')[:4]
            # extract whatever we are interested in
            if sty in WANTED_SEMANTIC_TYPES:
                cuis.add(cui)
    return cuis


def parse_mrconso(archive_path, data_path: Union[str, bytes], wanted: set) -> dict:
    umls_xrefs = {}
    with open_anyfile((archive_path, data_path), 'r') as f:
        for line in f:
            line = line.rstrip('\n').split('|')
            cui, lat, ts = line[:3]
            # ignore the line if language not wanted or not a disease
            if not lat == WANTED_LAT or cui not in wanted:
                continue
            sab, _, code = line[11:14]
            if sab not in SAB_MAPPING:
                continue  # we are not interested in it
            umls_xrefs.setdefault(cui, {}).setdefault(
                "umls", {}).setdefault(SAB_MAPPING[sab], {}).setdefault(
                    TS_MAPPING[ts], []).append(code)
    # I wanted to use map() but doing it nested is harder than this
    for cui in umls_xrefs:
        for sab in umls_xrefs[cui]["umls"]:
            for preferred in umls_xrefs[cui]["umls"][sab]:
                umls_xrefs[cui]["umls"][sab][preferred] = unlist_and_deduplicate(
                    umls_xrefs[cui]["umls"][sab][preferred])
        umls_xrefs[cui]['umls']['umls'] = cui
    return umls_xrefs


def get_primary_ids(cuis: list):
    primary_id_mapping = {}
    s = requests.Session()
    # /v1/query is read-only, so POSTs are safe to retry
    retries = Retry(total=5, backoff_factor=1,
                    status_forcelist=[500, 502, 503, 504],
                    allowed_methods=['POST'])
    s.mount(API_ENDPOINT, HTTPAdapter(max_retries=retries))
    for cui_page in paginate(list(cuis), QUERY_BATCH_SIZE):
        data = {'q': ', '.join(cui_page), 'scopes': 'mondo.xrefs.umls',
                'fields': '_id'}
        response = s.post(API_ENDPOINT, data=data, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        for result in response.json():
            cui = result['query']
            # either build a list of primary IDs or use UMLS:id
            if '_id' in result:
                primary_id_mapping.setdefault(cui, []).append(result['_id'])
            elif result.get('notfound', False):
                primary_id_mapping[cui] = [f'UMLS:{cui}']
    return primary_id_mapping


def get_download_url():
    res = requests.get(
        "https://www.nlm.nih.gov/research/umls/licensedcontent/umlsknowledgesources.html",
        timeout=REQUEST_TIMEOUT)
    # Raise error if status is not 200
    res.raise_for_status()
    html = bs4.BeautifulSoup(res.text, 'lxml')
    # Get the table of metathesaurus release files
    table = html.find(
        "table", attrs={"class": "usa-table border-base-lighter margin-bottom-4"})
    if table is None:
        raise ParserException("Could not find UMLS release table.")
    rows = table.find_all('tr')
    # The header of the first column should be 'Release'
    header = rows[0].find_all('th')[0].text.strip() if rows else None
    if header != 'Release':
        raise ParserException("Could not parse url from html table.")
    try:
        # Get the url from the link
        url = rows[1].find_all('td')[0].a["href"]
        # Create the url using the api aky
        url = f'https://uts-ws.nlm.nih.gov/download?url={url}&apiKey={UMLS_API_KEY}'
        return url
    except Exception as e:
        raise ParserException(
            f"Can't find or parse url from table field {url}: {e}")


def download_file(url, file_path):
    parsed_url = urlparse(url)
    if parsed_url.scheme != "https":
        raise ParserException(
            f"Refusing to download from URL scheme: {parsed_url.scheme}")

    with requests.get(url, stream=True, timeout=REQUEST_TIMEOUT) as response:
        response.raise_for_status()
        with open(file_path, "wb") as out:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    out.write(chunk)


def load_data(data_folder):
    try:
        metathesaurus_file = glob.glob(os.path.join(
            data_folder, '*metathesaurus-release.zip'))[0]
    except IndexError:
        url = get_download_url()
        # Use re.sub to replace all characters after "apiKey=" with asterisks
        pii_url = re.sub(r"(apiKey=).*", r"\1" + "*" *
                         len(re.search(r"(apiKey=)(.*)", url).group(2)), url)
        logger.info("""Could not find metathesaurus archive in {}.
                     Downloading UMLS Metathesaurus file automatically:
                     {}
                     """.format(data_folder, pii_url))
        # Download UMLS file to data folder
        download_file(url, os.path.join(
            data_folder, 'metathesaurus-release.zip'))
        # Get the downloaded file path
        metathesaurus_file = glob.glob(os.path.join(
            data_folder, '*metathesaurus-release.zip'))[0]
    file_list = zipfile.ZipFile(metathesaurus_file, mode='r').namelist()
    try:
        mrsty_path = [f for f in file_list if f.endswith('MRSTY.RRF')][0]
    except IndexError:
        raise FileNotFoundError("Could not find MRSTY.RRF in archive.")
    try:
        mrconso_path = [f for f in file_list if f.endswith('MRCONSO.RRF')][0]
    except IndexError:
        raise FileNotFoundError("Could not find MRCONSO.RRF in archive.")
    # Parse files
    cui_wanted = parse_mrsty(metathesaurus_file, mrsty_path)
    umls_xrefs = parse_mrconso(
        metathesaurus_file, mrconso_path, wanted=cui_wanted)
    # obtain primary id for CUIs that actually has data
    # TODO: I don't like how every time it has to call the APIs to get the primary IDs
    primary_id_map = get_primary_ids(list(umls_xrefs.keys()))

    # Reverse the mapping to get the primary_id to CUI mapping and check for duplicates
    # CUI/UMLS to _id relationship is many-to-many, and we use Merger storage to combine fields.
    # We can use this list to check that the merge happens correctly.
    primary_id_to_cui = {}
    for cui in umls_xrefs:
        for primary_id in primary_id_map[cui]:
            primary_id_to_cui.setdefault(primary_id, []).append(cui)
    for primary_id in primary_id_to_cui:
        if len(primary_id_to_cui[primary_id]) > 1:
            logger.info(
                "Primary ID %s is mapped to multiple CUIs: %s",
                primary_id,
                primary_id_to_cui[primary_id])

    # Set primary id for documents. Create duplicate documents for the one-to-many case.
    for cui in umls_xrefs:
        for primary_id in primary_id_map[cui]:
            umls_xref = umls_xrefs[cui]
            # Ensure all UMLS identifiers are properly prefixed when they're CUI-based
            if (
                primary_id == cui
                or (primary_id.startswith('C')
                    and not primary_id.startswith('UMLS:'))
            ):
                primary_id = f'UMLS:{primary_id}'
            umls_xref['_id'] = primary_id
            yield umls_xref
