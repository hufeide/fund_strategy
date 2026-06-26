import pandas as pd
import numpy as np
import os
import glob

CHUNKSIZE = 100000

def find_files(base_path, instrument_code):
    pattern = f"{base_path}/**/*{instrument_code}*.csv"
    files = glob.glob(pattern, recursive=True)
    files.sort()
    return files

def load_and_merge_files(files):
    all_chunks = []
    for file in files:
        for chunk in pd.read_csv(file, chunksize=CHUNKSIZE):
            if 'Unnamed: 0' in chunk.columns:
                chunk = chunk.drop('Unnamed: 0', axis=1)
            all_chunks.append(chunk)
    
    if not all_chunks:
        return pd.DataFrame()
    
    merged_df = pd.concat(all_chunks, ignore_index=True)
    merged_df['trade_time'] = pd.to_datetime(merged_df['trade_time'])
    merged_df = merged_df.sort_values('trade_time').reset_index(drop=True)
    
    return merged_df

def handle_missing_values(df):
    numeric_cols = df.select_dtypes(include=[np.number]).columns
    for col in numeric_cols:
        df[col] = df[col].ffill().bfill()
    return df

def handle_outliers(df):
    numeric_cols = ['pre_close', 'last', 'open', 'high', 'low', 'close', 'volume', 'amount', 'iopv']
    
    for col in numeric_cols:
        if col in df.columns:
            Q1 = df[col].quantile(0.25)
            Q3 = df[col].quantile(0.75)
            IQR = Q3 - Q1
            lower_bound = Q1 - 1.5 * IQR
            upper_bound = Q3 + 1.5 * IQR
            
            df.loc[(df[col] < lower_bound) | (df[col] > upper_bound), col] = np.nan
    
    df = handle_missing_values(df)
    return df

def get_time_range(df):
    start_time = df['trade_time'].min()
    end_time = df['trade_time'].max()
    start_str = start_time.strftime('%Y%m%d')
    end_str = end_time.strftime('%Y%m%d')
    return start_str, end_str

def save_merged_data(df, instrument_code, output_dir):
    if not os.path.exists(output_dir):
        os.makedirs(output_dir)
    
    start_str, end_str = get_time_range(df)
    code = instrument_code.split('.')[0]
    filename = f"{code}_{start_str}_{end_str}_merged.csv"
    filepath = os.path.join(output_dir, filename)
    
    df.to_csv(filepath, index=False)
    print(f"Successfully saved: {filepath}")
    
    return filepath

def process_instrument(base_path, output_dir, code):
    files = find_files(base_path, code)
    if not files:
        print(f"No files found for {code}")
        return
    
    print(f"Loading {len(files)} files for {code}...")
    df = load_and_merge_files(files)
    
    if df.empty:
        print(f"No data for {code}")
        return
    
    print(f"Processing {len(df)} rows for {code}...")
    df = handle_missing_values(df)
    df = handle_outliers(df)
    save_merged_data(df, code, output_dir)

def main():
    base_path = '/data/hxf/bigmodel/my_agent_team/new/test'
    output_dir = os.path.join(base_path, 'merged_data')
    
    if not os.path.exists(output_dir):
        os.makedirs(output_dir)
    
    print("Processing ETF data...")
    for code in ['511090', '511130']:
        process_instrument(base_path, output_dir, code)
    
    print("\nProcessing bond data...")
    for code in ['019742', '019776', '019789']:
        process_instrument(base_path, output_dir, code)
    
    print("\nAll data processing completed.")

if __name__ == '__main__':
    main()