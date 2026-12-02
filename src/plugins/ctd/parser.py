import gzip
import json
import math
import os
from collections import defaultdict

import pandas as pd
from biothings.utils.dataload import dict_sweep, unlist


def clean_nan(obj):
    """Recursively replace float NaN with None so dict_sweep can remove them."""
    if isinstance(obj, dict):
        return {k: clean_nan(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [clean_nan(v) for v in obj]
    elif isinstance(obj, float) and math.isnan(obj):
        return None
    return obj


# Build a dictionary to map from UMLS identifier to MONDO ID
def construct_mesh_omim_to_mondo_library(file_path_mondo):
    umls_2_mondo = defaultdict(list)
    with open(file_path_mondo) as f:
        data = json.loads(f.read())
        mondo_docs = data['graphs'][0]['nodes']
        for record in mondo_docs:
            if 'id' in record and record['id'].startswith('http://purl.obolibrary.org/obo/MONDO_'):
                if 'meta' in record and 'xrefs' in record['meta']:
                    for _xref in record['meta']['xrefs']:
                        prefix = _xref['val'].split(':')[0]
                        if prefix.lower() == 'mesh' or prefix.lower() == 'omim':
                            mondo_id = 'MONDO:' + record['id'].split('_')[-1]
                            umls_2_mondo[_xref['val'].upper()].append(mondo_id)
    return umls_2_mondo


# Columns of the CTD files, as listed in their "# Fields:" header, and the names we read them as
PATHWAY_FIELDS = ['DiseaseName', 'DiseaseID', 'PathwayName', 'PathwayID', 'InferenceGeneSymbol']
PATHWAY_NAMES = ['DiseaseName', 'DiseaseID', 'pathway_name', 'pathway_id', 'inference_gene_symbol']
CHEMICAL_FIELDS = ['ChemicalName', 'ChemicalID', 'CasRN', 'DiseaseName', 'DiseaseID', 'DirectEvidence',
                   'OrganismTerms', 'InferenceGeneSymbol', 'InferenceScore', 'OmimIDs', 'PubMedIDs']
CHEMICAL_NAMES = ['chemical_name', 'mesh_chemical_id', 'cas_registry_number', 'DiseaseName', 'DiseaseID',
                  'direct_evidence', 'organism_terms', 'inference_gene_symbol', 'inference_score', 'omim_id',
                  'pubmed']
# read but not loaded (yet): adding it to the docs needs a mapping for it
CHEMICAL_SKIPPED = {'organism_terms'}


def check_fields(file_path, expected):
    """
    Fail clearly when a CTD file's columns (its "# Fields:" header) aren't the expected ones,
    instead of reading them shifted. CTD added OrganismTerms to CTD_chemicals_diseases in 2026-11.
    """
    with gzip.open(file_path, 'rt') as f:
        for line in f:
            if not line.startswith('#'):
                break
            if line.strip() == '# Fields:':
                fields = next(f).lstrip('#').strip().split(',')
                if fields != expected:
                    raise ValueError(f"Unexpected columns in {os.path.basename(file_path)}: {fields}, "
                                     f"expected {expected}")
                return
    raise ValueError(f"No '# Fields:' header found in {os.path.basename(file_path)}")


def process_pathway(file_path_pathway):
    check_fields(file_path_pathway, PATHWAY_FIELDS)
    # read in the data frame
    df_disease_pathway = pd.read_csv(file_path_pathway, sep=',', comment='#', compression='gzip',
                                     names=PATHWAY_NAMES, dtype=str)
    d = {}
    # going to merge records with the same disease - pathway (but different inference_gene_symbol values)
    for grp, subdf in df_disease_pathway.groupby(['DiseaseID', 'pathway_id']):
        # make a new record
        record_dict = {
            'source': 'CTD',
            'pathway_name': subdf['pathway_name'].tolist()[0]}
        # name the field based on pathway database
        tempPathwayID = grp[1].split(':')
        record_dict[tempPathwayID[0].lower(
        ) + '_pathway_id'] = tempPathwayID[1]
        # get the inference gene symbol list
        tempGeneL = subdf['inference_gene_symbol'].unique().tolist()
        if len(tempGeneL) == 1:
            record_dict['inference_gene_symbol'] = tempGeneL[0]
        else:
            record_dict['inference_gene_symbol'] = tempGeneL
        # if disease key already exists in d
        if d.get(grp[0]):
            d[grp[0]].append(record_dict)
        else:
            d[grp[0]] = [record_dict]
        # note: <20 diseases have >1000 unique pathways linked to them
    return d


def process_chemical(file_path_chemical):
    check_fields(file_path_chemical, CHEMICAL_FIELDS)
    chunksize = 100000
    d = []
    for chunk in pd.read_csv(
            file_path_chemical,
            chunksize=chunksize,
            sep=',',
            comment='#',
            compression='gzip',
            names=CHEMICAL_NAMES,
            dtype=str):
        temp_chunk = chunk.copy()
        # Replace empty values with None
        temp_chunk = temp_chunk.where((pd.notnull(temp_chunk)), None)
        # remove all inferred annotations
        # there will be <5 disease keys with >1000 chemicals annotated to them
        temp_chunk = temp_chunk[~ temp_chunk['direct_evidence'].isna()]
        # only work with records if the dataframe still has records
        if not temp_chunk.empty:
            temp_chunk = temp_chunk.where((pd.notnull(temp_chunk)), None)
            # add new column called source
            temp_chunk['source'] = 'CTD'
            # the record in these fields are separated by '|', need to convert them into list
            for field_id in ['omim_id', 'pubmed']:
                temp_chunk[field_id] = temp_chunk[field_id].apply(
                    lambda x: x.split('|') if isinstance(x, str) and '|' in x else x)
            for did, subdf in temp_chunk.groupby('DiseaseID'):
                records = subdf.to_dict(orient='records')
                chemical_related = [{k: v for k, v in record.items(
                ) if k not in {'DiseaseName', 'DiseaseID'} | CHEMICAL_SKIPPED} for record in records]
                drecord = {'_id': did, 'chemical': chemical_related}
                d.append(drecord)
    finalDict = {}
    # For now, I'm not merging records. Current data situation is separate records when relationship is marker/mechanism AND therapeutic
    for ele in d:
        tempID = ele['_id']
        # if an entry for this disease already exists in the dictionary
        if tempID in finalDict.keys():
            finalDict[tempID] = finalDict[tempID] + ele['chemical']
        else:
            finalDict[tempID] = ele['chemical']
    return finalDict

# def calculate_mondo_mismatch():
#     d_go_bp = process_go(file_path_disease_go_bp)
#     d_go_mf = process_go(file_path_disease_go_mf)
#     d_go_cc = process_go(file_path_disease_go_cc)
#     d_pathway = process_pathway(file_path_disease_pathway)
#     mesh_omim_2_mondo = construct_mesh_omim_to_mondo_library(file_path_mondo)
#     matched = []
#     mismatched = []
#     for disease_id in set(list(d_go_bp.keys()) + list(d_go_mf.keys()) + list(d_go_cc.keys()) + list(d_pathway.keys())):
#         if disease_id in mesh_omim_2_mondo:
#             matched.append(disease_id)
#         else:
#             mismatched.append(disease_id)
#     return {'matched': matched, 'mismatch': mismatched}


def load_data(data_folder):
    file_path_disease_pathway = os.path.join(
        data_folder, 'CTD_diseases_pathways.csv.gz')
    file_path_disease_chemical = os.path.join(
        data_folder, 'CTD_chemicals_diseases.csv.gz')
    file_path_mondo = os.path.join(data_folder, 'mondo.json')
    d_pathway = process_pathway(file_path_disease_pathway)
    print('loaded pathway data')
    d_chemical = process_chemical(file_path_disease_chemical)
    print('loaded chemical data')
    mesh_omim_2_mondo = construct_mesh_omim_to_mondo_library(file_path_mondo)
    for disease_id in set(list(d_pathway.keys()) + list(d_chemical.keys())):
        if disease_id in mesh_omim_2_mondo:
            mondo_id = mesh_omim_2_mondo[disease_id]
            for _mondo in mondo_id:
                if disease_id.startswith('MESH'):
                    _doc = {'_id': _mondo,
                            'ctd': {
                                'mesh': disease_id.split(':')[1],
                                'pathway_related_to_disease': d_pathway.get(disease_id, {}),
                                'chemical_related_to_disease': d_chemical.get(disease_id, {})
                            }
                            }
                else:
                    _doc = {'_id': _mondo,
                            'ctd': {
                                'omim': disease_id.split(':')[1],
                                'pathway_related_to_disease': d_pathway.get(disease_id, {}),
                                'chemical_related_to_disease': d_chemical.get(disease_id, {})
                            }
                            }
                _doc = dict_sweep(unlist(clean_nan(_doc)), [None])
                yield _doc
        else:
            if disease_id.startswith('MESH'):
                _doc = {'_id': disease_id,
                        'ctd': {
                            'mesh': disease_id.split(':')[1],
                            'pathway_related_to_disease': d_pathway.get(disease_id, {}),
                            'chemical_related_to_disease': d_chemical.get(disease_id, {})
                        }
                        }
            else:
                _doc = {'_id': disease_id,
                        'ctd': {
                            'omim': disease_id.split(':')[1],
                            'pathway_related_to_disease': d_pathway.get(disease_id, {}),
                            'chemical_related_to_disease': d_chemical.get(disease_id, {})
                        }
                        }
            _doc = dict_sweep(unlist(clean_nan(_doc)), [None])
            yield _doc
